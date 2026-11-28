import json

import pytest

from veille.llm import Gemini, LLMError, RechercheIndisponible, extraire_json
from conftest import FausseReponse


class SessionGemini:
    """Simule l'API Gemini : un comportement par modèle."""

    def __init__(self, comportements, modeles_listes=("gemini-2.5-flash", "gemini-3.8-flash", "gemini-2.5-pro")):
        self.comportements = comportements
        self.modeles_listes = modeles_listes
        self.appels = []

    def get(self, url, **kw):
        return FausseReponse(json.dumps({"models": [{"name": f"models/{m}"} for m in self.modeles_listes]}))

    def post(self, url, **kw):
        modele = url.split("/models/")[1].split(":")[0]
        corps = json.loads(kw["data"])
        self.appels.append((modele, corps))
        c = self.comportements.get(modele, (404, {"error": {"message": "not found"}}))
        statut, d = c
        return FausseReponse(json.dumps(d), statut)


def ok(texte, sources=()):
    cand = {"content": {"parts": [{"text": "réflexion", "thought": True}, {"text": texte}]}}
    if sources:
        cand["groundingMetadata"] = {"groundingChunks": [{"web": {"uri": u, "title": "t"}} for u in sources]}
    return 200, {"candidates": [cand]}


MODELES = {"flash": ["gemini-2.5-flash", "gemini-3.8-flash"], "pro": ["gemini-2.5-pro"],
           "recherche": ["gemini-2.5-flash"]}


def test_repli_sur_le_modele_suivant():
    s = SessionGemini({"gemini-2.5-flash": (429, {"error": {"message": "Quota exceeded: requests per day"}}),
                       "gemini-3.8-flash": ok('{"a": 1}')})
    g = Gemini("cle", MODELES, pause=0, session=s)
    r = g.generer("x", json_mode=True)
    assert r.modele == "gemini-3.8-flash" and r.json() == {"a": 1}
    assert s.appels[0][1]["generationConfig"]["responseMimeType"] == "application/json"
    # le modèle épuisé n'est plus essayé
    g.generer("y")
    assert [a[0] for a in s.appels].count("gemini-2.5-flash") == 1


def test_pro_se_replie_sur_flash():
    s = SessionGemini({"gemini-2.5-pro": (400, {"error": {"message": "free tier not available"}}),
                       "gemini-2.5-flash": ok("lettre")})
    r = Gemini("cle", MODELES, pause=0, session=s).generer("x", niveau="pro")
    assert r.modele == "gemini-2.5-flash" and r.texte == "lettre"


def test_recherche_web_et_sources():
    s = SessionGemini({"gemini-2.5-flash": ok("{}", ["https://a.org"])})
    r = Gemini("cle", MODELES, pause=0, session=s).generer("x", recherche=True)
    assert r.sources[0]["uri"] == "https://a.org"
    assert s.appels[0][1]["tools"] == [{"google_search": {}}]


def test_recherche_indisponible_coupe_la_recherche_seulement():
    s = SessionGemini({"gemini-2.5-flash": (400, {"error": {"message": "Search grounding is not supported"}}),
                       "gemini-3.8-flash": ok("ok")})
    g = Gemini("cle", MODELES, pause=0, session=s)
    with pytest.raises(RechercheIndisponible):
        g.generer("x", recherche=True)
    with pytest.raises(RechercheIndisponible):
        g.generer("x", recherche=True)
    assert len(s.appels) == 1  # pas de nouvel essai inutile
    assert g.generer("x").texte == "ok"  # le reste fonctionne


def test_erreur_claire_si_aucun_modele():
    with pytest.raises(LLMError):
        Gemini("cle", MODELES, pause=0, session=SessionGemini({})).generer("x")
    with pytest.raises(LLMError):
        Gemini("", MODELES)


def test_extraire_json():
    assert extraire_json('```json\n{"a": [1]}\n```') == {"a": [1]}
    assert extraire_json('Voici : {"b": 2} fin') == {"b": 2}
    with pytest.raises(LLMError):
        extraire_json("pas de json")


def test_recherche_desactivee_par_liste_vide():
    s = SessionGemini({})
    g = Gemini("cle", {**MODELES, "recherche": []}, pause=0, session=s)
    with pytest.raises(RechercheIndisponible):
        g.generer("x", recherche=True)
    assert s.appels == []


def test_surcharge_generale_on_attend_et_on_reessaie(monkeypatch):
    import veille.llm as llm
    monkeypatch.setattr(llm.time, "sleep", lambda s: None)
    surcharge = (503, {"error": {"message": "This model is currently experiencing high demand."}})

    class Session(SessionGemini):
        def post(self, url, **kw):
            # tout est surchargé pendant les 4 premiers appels (un tour complet), puis ça répond
            if len(self.appels) >= 4:
                self.comportements = {"gemini-2.5-flash": ok("bonjour")}
            return super().post(url, **kw)

    s = Session({"gemini-2.5-flash": surcharge, "gemini-3.8-flash": surcharge})
    g = Gemini("cle", MODELES, pause=0, session=s)
    assert g.generer("x").texte == "bonjour"
    assert g._attendu == 60

    # quota ou modèle absent : pas d'attente inutile
    s2 = SessionGemini({"gemini-2.5-flash": (404, {"error": {"message": "not found"}})})
    g2 = Gemini("cle", MODELES, pause=0, session=s2)
    with pytest.raises(LLMError):
        g2.generer("x")
    assert g2._attendu == 0


# -- Repli Groq quand Gemini est saturé ------------------------------------------
from veille.llm import AvecRepli, Groq, depuis_env  # noqa: E402


class SessionGroq:
    def __init__(self, comportements, modeles=("openai/gpt-oss-120b", "llama-3.3-70b-versatile", "whisper-large-v3")):
        self.comportements, self.modeles, self.appels = comportements, modeles, []

    def get(self, url, **kw):
        return FausseReponse(json.dumps({"data": [{"id": m, "active": True} for m in self.modeles]}))

    def post(self, url, **kw):
        corps = json.loads(kw["data"])
        self.appels.append(corps)
        statut, d = self.comportements.get(corps["model"], (404, {"error": {"message": "model not found"}}))
        return FausseReponse(json.dumps(d), statut)


def groq_ok(texte):
    return 200, {"choices": [{"message": {"content": texte}}]}


def test_groq_prend_le_relais_si_gemini_sature():
    sature = (503, {"error": {"message": "high demand"}})
    g = Gemini("cle", MODELES, pause=0, session=SessionGemini({"gemini-2.5-flash": sature, "gemini-3.8-flash": sature}))
    g.attentes_surcharge, g.attente_max = [], 0
    import veille.llm as L
    L.time.sleep, ancien = (lambda s: None), L.time.sleep
    try:
        sq = SessionGroq({"openai/gpt-oss-120b": groq_ok('{"a": 1}')})
        r = AvecRepli(g, Groq("k", ["openai/gpt-oss-120b"], session=sq)).generer("x", tache="lettre", json_mode=True)
    finally:
        L.time.sleep = ancien
    assert r.modele == "groq/openai/gpt-oss-120b" and r.json() == {"a": 1}
    assert sq.appels[0]["response_format"] == {"type": "json_object"}


def test_groq_noms_perimes_prend_le_plus_gros_modele():
    sq = SessionGroq({"openai/gpt-oss-120b": groq_ok("ok")})
    r = Groq("k", ["ancien-modele"], session=sq).generer("x")
    assert r.texte == "ok" and sq.appels[0]["model"] == "openai/gpt-oss-120b"


def test_recherche_jamais_sur_groq():
    with pytest.raises(RechercheIndisponible):
        Groq("k", [], session=SessionGroq({})).generer("x", recherche=True)


def test_depuis_env_sans_cle_groq(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "g")
    monkeypatch.delenv("GROQ_API_KEY", raising=False)
    assert isinstance(depuis_env({"modeles": MODELES}), Gemini)
    monkeypatch.setenv("GROQ_API_KEY", "q")
    m = depuis_env({"modeles": MODELES})
    assert isinstance(m, AvecRepli) and m.recherche_ok is True


def test_recherche_web_via_groq_compound_quand_gemini_ne_cherche_pas():
    g = Gemini("cle", {**MODELES, "recherche": []}, pause=0, session=SessionGemini({}))
    rep = (200, {"choices": [{"message": {
        "content": '{"offres": [{"titre": "PhD IoT", "lien": "https://u.edu/phd"}]}',
        "executed_tools": [{"search_results": {"results": [{"title": "PhD edge", "url": "https://v.edu/x"}]}}]}}]})
    sq = SessionGroq({"groq/compound-mini": rep}, modeles=("groq/compound-mini", "openai/gpt-oss-120b"))
    m = AvecRepli(g, Groq("k", [], session=sq, recherche=["groq/compound-mini"]))
    r = m.generer("x", tache="recherche", recherche=True)
    assert r.modele == "groq/groq/compound-mini" and r.json()["offres"][0]["lien"] == "https://u.edu/phd"
    assert r.sources == [{"uri": "https://v.edu/x", "titre": "PhD edge"}]
    assert m.recherche_ok is True
