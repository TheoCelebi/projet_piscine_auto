"""Aucun test ne touche HeitzFit, ntfy ou Telegram : tout accès au réseau échoue."""

from datetime import datetime, timedelta

import pytest
import requests

from piscine_bot import __main__ as principal, etat as mod_etat, famille, notif
from piscine_bot.etat import Etat
from piscine_bot.heitzfit import PARIS, HeitzfitError

SECRETS = ("HEITZFIT_EMAIL", "HEITZFIT_PASSWORD", "NTFY_TOPIC", "NTFY_TOPIC_MERE", "NTFY_EMAIL_MERE",
           "TELEGRAM_TOKEN", "TELEGRAM_CHAT_ID")


class FauxHeitzfit:
    """Le planning et les réservations de la piscine, en mémoire."""

    def __init__(self):
        self.seances, self.reservees, self.en_panne, self.refus = [], set(), False, []
        self.appels = 0

    def _verifier(self):
        if self.en_panne:
            raise HeitzfitError("HTTP 503", status=503)

    def planning(self, jour, nb_jours=1):
        self._verifier()
        fin = jour + timedelta(days=nb_jours)
        return [s for s in self.seances if jour <= s["debut"].date() < fin]

    def mes_reservations(self):
        self._verifier()
        return set(self.reservees)

    def reserver(self, id_seance, **_):
        self.appels += 1
        if self.refus:
            raise self.refus.pop(0)
        self.reservees.add(id_seance)


@pytest.fixture(autouse=True)
def isole(monkeypatch):
    for nom in SECRETS:
        monkeypatch.delenv(nom, raising=False)

    def interdit(*a, **k):
        raise AssertionError("accès au réseau pendant un test")
    monkeypatch.setattr(requests.Session, "request", interdit)
    monkeypatch.setattr(principal.time, "sleep", lambda s: None)


@pytest.fixture
def horloge(monkeypatch):
    """Fixe l'heure de Paris vue par tout le bot."""
    class Horloge(datetime):
        instant = datetime(2026, 11, 18, 10, 5, tzinfo=PARIS)  # un mercredi

        @classmethod
        def now(cls, tz=None):
            return cls.instant.astimezone(tz) if tz else cls.instant.replace(tzinfo=None)

    for module in (principal, mod_etat, famille, notif):
        monkeypatch.setattr(module, "datetime", Horloge)

    def regler(*a):
        Horloge.instant = datetime(*a, tzinfo=PARIS)
    return regler


@pytest.fixture
def messages(monkeypatch):
    """Notifications envoyées : (public, titre, texte)."""
    recus = []
    monkeypatch.setattr(principal, "admin", lambda t, m, **k: recus.append(("admin", t, m)))
    monkeypatch.setattr(principal, "prevenir", lambda t, m, **k: recus.append(("elle", t, m)))
    monkeypatch.setattr(famille, "famille", lambda t, m, **k: recus.append(("elle", t, m)))
    return recus


@pytest.fixture
def seance():
    def creer(i, *quand, activite="AQUABIKE", salle="03-BALNEOTHÉRAPIE", prises=2, places=12):
        return {"id": i, "activity": activite, "room": salle, "debut": datetime(*quand, tzinfo=PARIS),
                "placesTaken": prises, "placesMax": places, "deleted": False, "duration": 45}
    return creer


@pytest.fixture
def bot(tmp_path, horloge, messages):
    config = {"centre": 1, "regles": [{"salle": "BALNEO", "heure": "09:15"}], "detecter_annulations": True}
    b = principal.Bot(config, Etat(str(tmp_path / "etat.json")), reel=True)
    b.hf = FauxHeitzfit()
    return b
