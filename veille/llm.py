"""Client Gemini (palier gratuit) avec repli automatique entre modèles, puis sur Groq.

Chaque appel porte une « tâche » (tri, verification, lettre…). Le faux modèle
des tests s'en sert pour renvoyer une réponse prévue à l'avance.
"""
from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field

import requests

log = logging.getLogger(__name__)

API = "https://generativelanguage.googleapis.com/v1beta"


class LLMError(RuntimeError):
    pass


class RechercheIndisponible(LLMError):
    """La recherche web intégrée n'est pas disponible gratuitement."""


@dataclass
class Reponse:
    texte: str
    modele: str = ""
    sources: list[dict] = field(default_factory=list)

    def json(self):
        return extraire_json(self.texte)


def extraire_json(texte: str):
    """Lit du JSON même entouré de ```json … ``` ou de texte."""
    t = (texte or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.S)
    try:
        return json.loads(t)
    except json.JSONDecodeError:
        pass
    for ouvrant, fermant in (("{", "}"), ("[", "]")):
        debut, fin = t.find(ouvrant), t.rfind(fermant)
        if debut != -1 and fin > debut:
            try:
                return json.loads(t[debut : fin + 1])
            except json.JSONDecodeError:
                continue
    raise LLMError("Réponse du modèle illisible (JSON attendu)")


class Gemini:
    def __init__(self, cle: str, modeles: dict, pause: float = 6.0, session=None):
        if not cle:
            raise LLMError("Clé GEMINI_API_KEY absente")
        self.cle = cle
        self.modeles = modeles
        self.pause = pause
        # Attentes (s) avant de refaire un tour quand tous les modèles sont surchargés,
        # plafonnées à 8 minutes par exécution pour ne pas bloquer la veille.
        self.attentes_surcharge = [60, 120, 240]
        self.attente_max = 480
        self._attendu = 0
        self.http = session or requests.Session()
        self._disponibles: set[str] | None = None
        self._dernier_appel = 0.0
        self._epuises: set[str] = set()
        self._lenteurs: dict[str, int] = {}
        self.recherche_ok = True

    # -- modèles disponibles -------------------------------------------------
    def disponibles(self) -> set[str] | None:
        if self._disponibles is None:
            try:
                noms, jeton = set(), None
                while True:
                    params = {"pageSize": 200}
                    if jeton:
                        params["pageToken"] = jeton
                    r = self.http.get(f"{API}/models", params=params,
                                      headers={"x-goog-api-key": self.cle}, timeout=30)
                    r.raise_for_status()
                    d = r.json()
                    noms |= {m["name"].split("/", 1)[-1] for m in d.get("models", [])}
                    jeton = d.get("nextPageToken")
                    if not jeton:
                        break
                self._disponibles = noms
            except Exception as e:  # la liste est une aide, pas une obligation
                log.warning("Liste des modèles indisponible (%s)", type(e).__name__)
                self._disponibles = set()
        return self._disponibles or None

    def candidats(self, niveau: str) -> list[str]:
        liste = list(self.modeles.get(niveau) or [])
        if niveau == "pro":  # repli sur Flash
            liste += [m for m in self.modeles.get("flash", []) if m not in liste]
        dispo = self.disponibles()
        if dispo:
            filtres = [m for m in liste if m in dispo]
            liste = filtres or liste
        return [m for m in liste if m not in self._epuises]

    # -- appel ---------------------------------------------------------------
    def generer(self, prompt: str, *, tache: str = "", niveau: str = "flash",
                json_mode: bool = False, recherche: bool = False,
                systeme: str | None = None) -> Reponse:
        if recherche and not self.recherche_ok:
            raise RechercheIndisponible("Recherche web désactivée pour cette exécution")
        corps = {"contents": [{"role": "user", "parts": [{"text": prompt}]}]}
        if systeme:
            corps["systemInstruction"] = {"parts": [{"text": systeme}]}
        config = {}
        if json_mode and not recherche:
            config["responseMimeType"] = "application/json"
        if config:
            corps["generationConfig"] = config
        if recherche:
            corps["tools"] = [{"google_search": {}}]

        modeles = self.candidats("recherche" if recherche else niveau)
        erreurs = []
        # Si TOUS les modèles sont surchargés (503 « high demand ») ou injoignables, Google
        # demande de réessayer plus tard : on attend puis on refait un tour complet.
        for tour in range(len(self.attentes_surcharge) + 1):
            if tour:
                if self._attendu + self.attentes_surcharge[tour - 1] > self.attente_max:
                    break
                self._attendu += self.attentes_surcharge[tour - 1]
                log.warning("[%s] tous les modèles sont surchargés : nouvel essai dans %s s",
                            tache or "appel", self.attentes_surcharge[tour - 1])
                time.sleep(self.attentes_surcharge[tour - 1])
                modeles = self.candidats("recherche" if recherche else niveau)
            debut_tour = len(erreurs)
            for modele in modeles:
                for essai in range(2):
                    self._attendre()
                    try:
                        r = self.http.post(f"{API}/models/{modele}:generateContent",
                                           headers={"x-goog-api-key": self.cle,
                                                    "Content-Type": "application/json"},
                                           data=json.dumps(corps), timeout=90)
                    except requests.RequestException as e:
                        erreurs.append(f"{modele}: réseau ({type(e).__name__})")
                        log.warning("[%s] %s ne répond pas (%s) : modèle suivant", tache or "appel", modele, type(e).__name__)
                        self._lenteurs[modele] = self._lenteurs.get(modele, 0) + 1
                        if self._lenteurs[modele] >= 3:  # trop souvent lent : écarté pour cette exécution
                            self._epuises.add(modele)
                        break
                    if r.status_code == 200:
                        rep = self._lire(r.json(), modele)
                        if rep.texte.strip():
                            log.info("[%s] %s → %s", tache or "appel", niveau, modele)
                            return rep
                        erreurs.append(f"{modele}: réponse vide")
                        break
                    message = _message(r)
                    erreurs.append(f"{modele}: {r.status_code} {message[:120]}")
                    log.warning("[%s] %s refusé (%s %s)", tache or "appel", modele, r.status_code, message[:100])
                    if r.status_code == 429:
                        bas = message.lower()
                        if "per day" in bas or "perday" in bas or essai:
                            self._epuises.add(modele)  # quota du jour épuisé : modèle suivant
                            break
                        time.sleep(min(_retry_after(r), 60))
                        continue
                    if r.status_code >= 500:
                        time.sleep(5)
                        continue
                    # 400/403/404 : modèle absent, payant, ou outil non disponible
                    break
            du_tour = erreurs[debut_tour:]
            if not du_tour or not all(re.search(r": (5\d\d|réseau)", e) for e in du_tour):
                break  # quota, modèle absent… : attendre ne servirait à rien
        if recherche:
            self.recherche_ok = False
            raise RechercheIndisponible("; ".join(erreurs) or "aucun modèle de recherche")
        raise LLMError("Aucun modèle n'a répondu : " + "; ".join(erreurs))

    def _attendre(self):
        reste = self.pause - (time.monotonic() - self._dernier_appel)
        if reste > 0:
            time.sleep(reste)
        self._dernier_appel = time.monotonic()

    @staticmethod
    def _lire(d: dict, modele: str) -> Reponse:
        textes, sources = [], []
        for cand in d.get("candidates", [])[:1]:
            for part in (cand.get("content") or {}).get("parts", []):
                if part.get("text") and not part.get("thought"):
                    textes.append(part["text"])
            meta = cand.get("groundingMetadata") or {}
            for chunk in meta.get("groundingChunks", []):
                web = chunk.get("web") or {}
                if web.get("uri"):
                    sources.append({"uri": web["uri"], "titre": web.get("title", "")})
        return Reponse("".join(textes), modele, sources)


def _message(r) -> str:
    try:
        return r.json().get("error", {}).get("message", "") or r.text
    except ValueError:
        return r.text or ""


def _retry_after(r) -> float:
    try:
        return float(r.headers.get("Retry-After", 20))
    except ValueError:
        return 20.0


class FauxModele:
    """Modèle factice pour les tests : réponses choisies selon la tâche."""

    def __init__(self, reponses: dict, recherche_ok: bool = True):
        self.reponses = reponses
        self.recherche_ok = recherche_ok
        self.appels: list[dict] = []

    def generer(self, prompt, *, tache="", niveau="flash", json_mode=False,
                recherche=False, systeme=None) -> Reponse:
        self.appels.append({"tache": tache, "niveau": niveau, "prompt": prompt, "recherche": recherche})
        if recherche and not self.recherche_ok:
            raise RechercheIndisponible("faux modèle : recherche coupée")
        rep = self.reponses.get(tache)
        if rep is None:
            raise LLMError(f"faux modèle : pas de réponse pour « {tache} »")
        if callable(rep):
            rep = rep(prompt)
        if isinstance(rep, Reponse):
            return rep
        texte = rep if isinstance(rep, str) else json.dumps(rep, ensure_ascii=False)
        return Reponse(texte, "faux-modele")


API_GROQ = "https://api.groq.com/openai/v1"


class Groq:
    """Repli gratuit (API compatible OpenAI) quand Gemini est saturé.

    Les modèles de la config sont essayés dans l'ordre ; si aucun n'existe plus,
    on prend les plus gros modèles de texte disponibles. La recherche web passe par
    les modèles « Compound » de Groq (recherche intégrée, palier gratuit).
    """

    def __init__(self, cle: str, modeles: list[str] | None = None, session=None,
                 recherche: list[str] | None = None):
        if not cle:
            raise LLMError("Clé GROQ_API_KEY absente")
        self.cle = cle
        self.modeles = list(modeles or [])
        self.http = session or requests.Session()
        self._disponibles: list[str] | None = None
        self._epuises: set[str] = set()
        self.modeles_recherche = list(recherche or [])
        self.recherche_ok = bool(self.modeles_recherche)

    def _entetes(self):
        return {"Authorization": f"Bearer {self.cle}", "Content-Type": "application/json"}

    def disponibles(self) -> list[str]:
        if self._disponibles is None:
            try:
                r = self.http.get(f"{API_GROQ}/models", headers=self._entetes(), timeout=30)
                r.raise_for_status()
                ids = [m["id"] for m in r.json().get("data", []) if m.get("active", True)]
                exclus = ("whisper", "tts", "guard", "embed", "vision", "playai", "orpheus")
                self._disponibles = [i for i in ids if not any(x in i.lower() for x in exclus)]
            except Exception as e:
                log.warning("Liste des modèles Groq indisponible (%s)", type(e).__name__)
                self._disponibles = []
        return self._disponibles

    def candidats(self) -> list[str]:
        dispo = self.disponibles()
        if not dispo:
            liste = self.modeles
        else:
            liste = [m for m in self.modeles if m in dispo]
            if not liste:  # noms de la config périmés : les plus gros modèles d'abord
                taille = lambda n: max([int(x) for x in re.findall(r"(\d+)b", n.lower())] or [0])
                liste = sorted(dispo, key=taille, reverse=True)[:3]
        return [m for m in liste if m not in self._epuises]

    def generer(self, prompt: str, *, tache: str = "", niveau: str = "flash",
                json_mode: bool = False, recherche: bool = False,
                systeme: str | None = None) -> Reponse:
        if recherche:
            if not self.recherche_ok:
                raise RechercheIndisponible("Groq : pas de recherche web")
            return self._rechercher(prompt, systeme, tache)
        messages = []
        sys_txt = systeme or ""
        if json_mode:
            sys_txt = (sys_txt + "\n\nRéponds uniquement avec du JSON valide.").strip()
        if sys_txt:
            messages.append({"role": "system", "content": sys_txt})
        messages.append({"role": "user", "content": prompt})
        erreurs = []
        for modele in self.candidats():
            corps = {"model": modele, "messages": messages, "temperature": 0.4}
            if json_mode:
                corps["response_format"] = {"type": "json_object"}
            for essai in range(2):
                try:
                    r = self.http.post(f"{API_GROQ}/chat/completions", headers=self._entetes(),
                                       data=json.dumps(corps), timeout=90)
                except requests.RequestException as e:
                    erreurs.append(f"groq/{modele}: réseau ({type(e).__name__})")
                    break
                if r.status_code == 200:
                    try:
                        texte = r.json()["choices"][0]["message"].get("content") or ""
                    except (ValueError, KeyError, IndexError):
                        texte = ""
                    if texte.strip():
                        log.info("[%s] repli Groq → %s", tache or "appel", modele)
                        return Reponse(texte, f"groq/{modele}")
                    erreurs.append(f"groq/{modele}: réponse vide")
                    break
                message = _message(r)
                erreurs.append(f"groq/{modele}: {r.status_code} {message[:120]}")
                log.warning("[%s] groq/%s refusé (%s %s)", tache or "appel", modele, r.status_code, message[:100])
                if r.status_code == 400 and json_mode and "json" in message.lower():
                    corps.pop("response_format", None)  # le modèle refuse le mode JSON strict
                    continue
                if r.status_code == 429:
                    if essai or "per day" in message.lower() or "tokens per day" in message.lower():
                        self._epuises.add(modele)
                        break
                    time.sleep(min(_retry_after(r), 60))
                    continue
                if r.status_code >= 500:
                    time.sleep(5)
                    continue
                break
        raise LLMError("Repli Groq sans réponse : " + ("; ".join(erreurs) or "aucun modèle"))

    def candidats_recherche(self) -> list[str]:
        """Modèles de recherche de la config, puis tout modèle « compound » visible."""
        dispo = self.disponibles()
        if not dispo:
            return list(self.modeles_recherche)
        if not getattr(self, "_liste_loguee", False):
            self._liste_loguee = True
            log.info("Modèles Groq visibles : %s", ", ".join(dispo)[:400])
        liste = [m for m in self.modeles_recherche if m in dispo]
        return liste + [m for m in dispo if "compound" in m and m not in liste]

    def _rechercher(self, prompt: str, systeme: str | None, tache: str) -> Reponse:
        messages = ([{"role": "system", "content": systeme}] if systeme else []) + \
                   [{"role": "user", "content": prompt}]
        erreurs = []
        for modele in [m for m in self.candidats_recherche() if m not in self._epuises]:
            corps = {"model": modele, "messages": messages}
            if "compound" not in modele:  # gpt-oss : outil de recherche intégré de Groq
                corps |= {"tools": [{"type": "browser_search"}], "tool_choice": "required"}
            for essai in range(2):
                try:
                    r = self.http.post(f"{API_GROQ}/chat/completions", headers=self._entetes(),
                                       data=json.dumps(corps), timeout=120)
                except requests.RequestException as e:
                    r = None
                    erreurs.append(f"groq/{modele}: réseau ({type(e).__name__})")
                    break
                bas = _message(r).lower() if r.status_code == 429 else ""
                if r.status_code == 429 and not essai and "per day" not in bas:
                    # limite par minute (les résultats de recherche sont longs) : on patiente
                    time.sleep(min(max(_retry_after(r), 20), 65))
                    continue
                break
            if r is None:
                continue
            if r.status_code == 200:
                try:
                    msg = r.json()["choices"][0]["message"]
                except (ValueError, KeyError, IndexError):
                    msg = {}
                texte = msg.get("content") or ""
                sources = []
                for outil in msg.get("executed_tools") or []:
                    for res in ((outil.get("search_results") or {}).get("results") or []):
                        if str(res.get("url", "")).startswith("http"):
                            sources.append({"uri": res["url"], "titre": res.get("title", "")})
                if texte.strip() or sources:
                    log.info("[%s] recherche → groq/%s (%d source(s))", tache or "appel", modele, len(sources))
                    return Reponse(texte, f"groq/{modele}", sources)
                erreurs.append(f"groq/{modele}: réponse vide")
                continue
            message = _message(r)
            erreurs.append(f"groq/{modele}: {r.status_code} {message[:120]}")
            log.warning("[%s] groq/%s refusé (%s %s)", tache or "appel", modele, r.status_code, message[:100])
            if r.status_code == 429 or r.status_code in (400, 403, 404):
                self._epuises.add(modele)
        if not [m for m in self.candidats_recherche() if m not in self._epuises]:
            self.recherche_ok = False
        raise RechercheIndisponible("; ".join(erreurs) or "Groq : aucun modèle de recherche")


class AvecRepli:
    """Essaie le modèle principal (Gemini), puis le repli (Groq) s'il échoue."""

    def __init__(self, principal, repli):
        self.principal = principal
        self.repli = repli

    def __getattr__(self, nom):  # disponibles… : ceux de Gemini
        return getattr(self.principal, nom)

    @property
    def recherche_ok(self) -> bool:
        return bool(self.principal.recherche_ok or getattr(self.repli, "recherche_ok", False))

    def generer(self, prompt: str, **kw) -> Reponse:
        try:
            return self.principal.generer(prompt, **kw)
        except RechercheIndisponible:
            if kw.get("recherche") and getattr(self.repli, "recherche_ok", False):
                return self.repli.generer(prompt, **kw)  # recherche web via Groq Compound
            raise
        except LLMError as e:
            log.warning("[%s] Gemini indisponible, repli sur Groq (%s)", kw.get("tache") or "appel", str(e)[:150])
            try:
                return self.repli.generer(prompt, **kw)
            except LLMError as e2:
                raise LLMError(f"{e} | {e2}") from e2


def depuis_env(config: dict):
    """Construit le modèle à partir de l'environnement (secrets GEMINI_API_KEY, GROQ_API_KEY)."""
    if config.get("provider", "gemini") != "gemini":
        raise LLMError("Seul le fournisseur « gemini » est prévu")
    g = Gemini(os.environ.get("GEMINI_API_KEY", ""), config.get("modeles", {}),
               pause=float(config.get("pause_entre_appels", 6)))
    cle_groq = os.environ.get("GROQ_API_KEY", "")
    if not cle_groq:
        return g
    g.attentes_surcharge, g.attente_max = [60], 60  # inutile d'attendre 8 min : le repli prend le relais
    rg = config.get("repli_groq") or {}
    return AvecRepli(g, Groq(cle_groq, rg.get("modeles", []), recherche=rg.get("recherche", [])))
