"""Pauses, rappels et messages Telegram."""

from datetime import date

import pytest

from piscine_bot import famille as fam
from piscine_bot.etat import Etat

NOEL = (date(2026, 12, 20), date(2027, 1, 3))


@pytest.mark.parametrize("texte, jour, attendu", [
    ("pause 20/12 au 3/1", date(2026, 11, 1), NOEL),
    ("pause 20/12 au 3/1", date(2026, 12, 24), NOEL),       # vacances déjà commencées
    ("pause 20/12 au 3/1", date(2027, 1, 2), NOEL),         # et presque finies
    ("pause 20/12 au 3/1", date(2027, 1, 4), (date(2027, 12, 20), date(2028, 1, 3))),
    ("Pause du 5.3 au 10-3", date(2026, 12, 24), (date(2027, 3, 5), date(2027, 3, 10))),
    ("20/12-03/01", date(2026, 11, 1), NOEL),
    ("20/12/26 au 3/1/2027", date(2026, 11, 1), NOEL),
    ("20/12 au 3/1/2027", date(2026, 11, 1), NOEL),
    ("20/12/2026 au 3/1", date(2026, 11, 1), NOEL),
    ("24/12 au 24/12", date(2026, 12, 24), (date(2026, 12, 24), date(2026, 12, 24))),
    ("29/2 au 2/3", date(2027, 12, 1), (date(2028, 2, 29), date(2028, 3, 2))),
    ("10/1 au 5/1", date(2026, 12, 24), None),              # inversées : pas une pause d'un an
    ("5/3/2020 au 10/3/2020", date(2026, 12, 24), None),
    ("31/2 au 5/3", date(2026, 12, 24), None),
    ("pause 20/12", date(2026, 12, 24), None),
    ("pause", date(2026, 12, 24), None),
])
def test_dates(texte, jour, attendu):
    assert fam.lire_dates(texte, jour) == attendu


def reserver(bot, *seances):
    bot.hf.seances = list(seances)
    bot.hf.reservees = bot.sur_compte = {s["id"] for s in seances}


def test_rappel_la_veille_une_seule_fois(bot, horloge, messages, seance):
    reserver(bot, seance(1, 2026, 11, 19, 9, 15), seance(2, 2026, 11, 20, 9, 15))
    horloge(2026, 11, 18, 18, 5), fam.rappels(bot)
    assert messages == []
    for h in (19, 20, 21):
        horloge(2026, 11, 18, h, 5), fam.rappels(bot)
    assert [(p, t) for p, t, _ in messages] == [("elle", "Piscine demain 🏊")]
    assert "9h15 : Aquabike" in messages[0][2] and messages[0][2].count("•") == 1


def test_rappel_retente_si_heitzfit_en_panne(bot, horloge, messages, seance):
    """Panne à 19 h : le rappel part à 20 h, il n'est pas perdu."""
    reserver(bot, seance(1, 2026, 11, 23, 9, 15))
    horloge(2026, 11, 22, 19, 5)  # un dimanche : rappel et récapitulatif
    bot.hf.en_panne = True
    bot.pour_elle()
    assert messages == []
    bot.hf.en_panne = False
    horloge(2026, 11, 22, 20, 5), bot.pour_elle(), bot.pour_elle()
    assert [t for _, t, _ in messages] == ["Piscine demain 🏊", "Ta semaine piscine"]
    assert Etat(bot.etat.chemin).extra["recap"] == "2026-11-22"


# ---------- Telegram ----------

class FauxTelegram:
    actif, chat_id = True, "42"
    recus, envoyes = [], []

    def nouvelles(self, offset):
        return [u for u in self.recus if u["update_id"] >= (offset or 0)]

    def envoyer(self, texte, boutons=None, **k):
        self.envoyes.append((texte, boutons))

    def acquitter(self, *a): pass


@pytest.fixture
def telegram(monkeypatch):
    FauxTelegram.recus, FauxTelegram.envoyes = [], []
    monkeypatch.setattr(fam, "Telegram", FauxTelegram)

    def ecrire(*textes, chat=42):
        n = len(FauxTelegram.recus)
        for k, t in enumerate(textes):
            corps = {"message": {"chat": {"id": chat}, "text": t}}
            if t.startswith("bouton "):
                corps = {"callback_query": {"id": "c", "data": t[7:], "message": {"chat": {"id": chat}}}}
            FauxTelegram.recus.append({"update_id": n + k + 1, **corps})
    ecrire.envoyes = lambda: [t for t, _ in FauxTelegram.envoyes]
    return ecrire


def test_pause_par_telegram_arrete_les_reservations(bot, horloge, telegram, seance):
    horloge(2026, 12, 24, 10, 5)
    s = seance(1, 2026, 12, 26, 9, 15)
    assert bot.voulue(s)
    telegram("pause 20/12 au 3/1"), bot.pour_elle(), bot.pour_elle()
    assert not bot.voulue(s) and bot.voulue(seance(2, 2027, 1, 4, 9, 15))
    assert len(telegram.envoyes()) == 1 and "C'est noté" in telegram.envoyes()[0]
    telegram("▶️ Reprendre"), bot.pour_elle()
    assert bot.voulue(s)


def test_message_pendant_une_panne_recoit_une_reponse(bot, telegram):
    bot.hf.en_panne = True
    telegram("📅 Mes séances", "Aide"), bot.pour_elle()
    premier, second = telegram.envoyes()
    assert "ne répond pas" in premier and second == fam.AIDE  # le message suivant est quand même traité


def test_bouton_cours(bot, telegram, seance):
    bot.hf.seances = [seance(1, 2026, 11, 20, 9, 15)]
    bot.hf.en_panne = True
    telegram("bouton cours:AQUABIKE"), bot.pour_elle()
    assert bot.etat.extra.get("activites_exclues", []) == []  # rien de changé à moitié
    bot.hf.en_panne = False
    telegram("bouton cours:AQUABIKE"), bot.pour_elle()
    assert bot.etat.extra["activites_exclues"] == ["AQUABIKE"] and not bot.voulue(bot.hf.seances[0])
    assert FauxTelegram.envoyes[-1][1] == [[("🚫 Aquabike", "cours:AQUABIKE")]]


def test_inconnu_ignore(bot, telegram):
    telegram("pause 20/12 au 3/1", "bouton reprendre", chat=666), bot.pour_elle()
    assert telegram.envoyes() == [] and "pauses" not in bot.etat.extra
