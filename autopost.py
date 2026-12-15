"""AutoPost: nimmt pro Kanal den nächsten Clip aus Google Drive und postet ihn
auf Instagram (Reel) und YouTube (Short). Läuft in GitHub Actions.

Modi:  posten | pruefen | test
"""
import base64, csv, datetime as dt, json, os, re, subprocess, sys, time
from zoneinfo import ZoneInfo

import requests

BERLIN = ZoneInfo("Europe/Berlin")
HIER = os.path.dirname(os.path.abspath(__file__))
STAND = os.path.join(HIER, "log", "stand.json")
LOGCSV = os.path.join(HIER, "log", "log.csv")

IG = os.environ.get("IG_BASIS", "https://graph.facebook.com")
IG_UPLOAD = os.environ.get("IG_UPLOAD_BASIS", "https://rupload.facebook.com")
IG_VERSION = "v25.0"
GOOGLE = os.environ.get("GOOGLE_BASIS", "https://www.googleapis.com")
OAUTH = os.environ.get("OAUTH_URL", "https://oauth2.googleapis.com/token")
POLL = float(os.environ.get("POLL_SEKUNDEN", "20"))
VORLAUF_MIN = 12      # so früh vor dem Termin darf ein Lauf schon vorbereiten
MAX_VERSUCHE = 3
MAX_IG_MB = 300


class Fehler(Exception):
    """Klarer Fehler: es wurde sicher NICHTS veröffentlicht."""


class Unklar(Exception):
    """Verbindung brach beim Veröffentlichen ab: evtl. ist der Post doch raus."""


# ---------- Hilfen ----------
def jetzt():
    t = os.environ.get("TEST_JETZT")
    return dt.datetime.fromisoformat(t).replace(tzinfo=BERLIN) if t else dt.datetime.now(BERLIN)


def lade(pfad, leer):
    if not os.path.exists(pfad):
        return leer
    with open(pfad, encoding="utf-8") as f:
        return json.load(f)


def schreibe(pfad, daten):
    with open(pfad + ".neu", "w", encoding="utf-8") as f:
        json.dump(daten, f, ensure_ascii=False, indent=1)
    os.replace(pfad + ".neu", pfad)


def sichern(text):
    """Stand sofort ins Repo schreiben. Klappt das nicht, wird nicht gepostet."""
    if os.environ.get("KEIN_GIT"):
        return
    def git(*a):
        return subprocess.run(["git", *a], cwd=HIER, capture_output=True, text=True)
    git("add", "log")
    if git("diff", "--cached", "--quiet").returncode == 0:
        return
    git("commit", "-m", text)
    for _ in range(3):
        if git("push").returncode == 0:
            return
        git("pull", "--rebase")
        time.sleep(2)
    raise Fehler("Der Stand konnte nicht im Repo gespeichert werden (git push).")


def logge(kanal, plattform, datei, status, info=""):
    neu = not os.path.exists(LOGCSV)
    with open(LOGCSV, "a", encoding="utf-8", newline="") as f:
        w = csv.writer(f, delimiter=";")
        if neu:
            w.writerow(["Zeit", "Kanal", "Plattform", "Datei", "Status", "Info"])
        w.writerow([jetzt().strftime("%d.%m.%Y %H:%M"), kanal, plattform, datei, status, info])
    print(f"[{kanal}] {plattform}: {datei} -> {status} {info}")


def melde_fehler(text):
    print(f"::error::{text}")


def api_text(r):
    try:
        e = r.json().get("error", {})
        if isinstance(e, dict):
            return e.get("error_user_msg") or e.get("message") or r.text[:300]
        return f"{e}: {r.json().get('error_description', '')}"
    except (ValueError, AttributeError):
        return r.text[:300]


def anfrage(methode, url, **kw):
    """Für ungefährliche Aufrufe: bei Netz-/Serverfehlern bis zu 3 Versuche."""
    kw.setdefault("timeout", 60)
    for i in range(3):
        try:
            r = requests.request(methode, url, **kw)
        except requests.RequestException as e:
            grund = f"Keine Verbindung ({type(e).__name__})"
        else:
            if r.status_code < 400:
                return r
            grund = f"{r.status_code}: {api_text(r)}"
            if r.status_code < 500 and r.status_code != 429:
                raise Fehler(grund)
        if i < 2:
            time.sleep(min(POLL, 5) * (i + 1))
    raise Fehler(grund)


# ---------- Geheimnisse ----------
def lade_geheim():
    roh = os.environ.get("AUTOPOST_GEHEIM", "").strip()
    if not roh:
        raise Fehler("Das GitHub-Secret AUTOPOST_GEHEIM fehlt.")
    try:
        g = json.loads(base64.b64decode(roh))
    except ValueError:
        raise Fehler("AUTOPOST_GEHEIM ist beschädigt. Bitte einrichten.py neu ausführen.")
    for w in [g["client_secret"], g["drive"], g["instagram"], *g["youtube"].values()]:
        maskiere(w)
    return g


def maskiere(wert):
    if wert and os.environ.get("GITHUB_ACTIONS"):
        print(f"::add-mask::{wert}")


def google_token(g, refresh):
    try:
        t = anfrage("POST", OAUTH, data={
            "client_id": g["client_id"], "client_secret": g["client_secret"],
            "refresh_token": refresh, "grant_type": "refresh_token"}).json()["access_token"]
    except Fehler as e:
        if "invalid_grant" in str(e):
            raise Fehler("Google-Anmeldung abgelaufen. Bitte einrichten.py neu ausführen und "
                         "prüfen, ob die Google-App auf „In Produktion“ steht.")
        raise
    maskiere(t)
    return t


# ---------- Google Drive ----------
class Drive:
    ORDNER = "application/vnd.google-apps.folder"

    def __init__(self, token):
        self.h = {"Authorization": f"Bearer {token}"}
        self.url = f"{GOOGLE}/drive/v3/files"

    def suche(self, q, felder="id,name,size"):
        aus, seite = [], None
        while True:
            p = {"q": q + " and trashed=false", "fields": f"nextPageToken,files({felder})",
                 "orderBy": "name", "pageSize": 200}
            if seite:
                p["pageToken"] = seite
            r = anfrage("GET", self.url, headers=self.h, params=p).json()
            aus += r.get("files", [])
            seite = r.get("nextPageToken")
            if not seite:
                return aus

    def ordner(self, name, eltern):
        da = self.suche(f"name='{name}' and '{eltern}' in parents and mimeType='{self.ORDNER}'")
        if da:
            return da[0]["id"]
        return anfrage("POST", self.url, headers=self.h, json={
            "name": name, "parents": [eltern], "mimeType": self.ORDNER}).json()["id"]

    def lies(self, fid):
        return anfrage("GET", f"{self.url}/{fid}", headers=self.h,
                       params={"alt": "media"}, timeout=600).content

    def freigeben(self, fid):
        """Macht den Clip kurz per Link abrufbar, weil Instagram ihn abholen muss."""
        p = anfrage("GET", f"{self.url}/{fid}/permissions", headers=self.h,
                    params={"fields": "permissions(id,type)"}).json()["permissions"]
        if any(x["type"] == "anyone" for x in p):
            return None          # war schon öffentlich, bleibt so
        return anfrage("POST", f"{self.url}/{fid}/permissions", headers=self.h,
                       json={"type": "anyone", "role": "reader"}).json()["id"]

    def sperren(self, fid, pid):
        if pid:
            anfrage("DELETE", f"{self.url}/{fid}/permissions/{pid}", headers=self.h)

    def verschiebe(self, fid, von, nach):
        anfrage("PATCH", f"{self.url}/{fid}", headers=self.h,
                params={"addParents": nach, "removeParents": von}, json={})


# ---------- Clips ----------
def datum_im_namen(name):
    m = re.match(r"(\d{4}-\d{2}-\d{2})", name)
    if not m:
        return None
    try:
        return dt.date.fromisoformat(m.group(1))
    except ValueError:
        return None


def waehle_clip(dateien, heute, schon):
    """Clip mit heutigem Datum im Namen zuerst, sonst der erste ohne Datum."""
    clips = [d for d in dateien if d["name"].lower().endswith(".mp4") and d["id"] not in schon]
    fest = [c for c in clips if datum_im_namen(c["name"]) == heute]
    frei = [c for c in clips if datum_im_namen(c["name"]) is None]
    return (fest or frei or [None])[0]


def lies_text(roh):
    text = roh.decode("utf-8-sig", errors="replace").replace("\r\n", "\n").strip()
    titel = ""
    zeilen = text.split("\n")
    if zeilen and zeilen[0].upper().startswith("TITEL:"):
        titel, text = zeilen[0][6:].strip(), "\n".join(zeilen[1:]).strip()
    if not text:
        raise Fehler("Die Textdatei ist leer.")
    if len(text) > 2200:
        raise Fehler(f"Die Caption hat {len(text)} Zeichen, Instagram erlaubt 2200.")
    if len(re.findall(r"#\w+", text)) > 30:
        raise Fehler("Mehr als 30 Hashtags, das lehnt Instagram ab.")
    titel = re.sub(r"[<>]", "", titel or text.split("\n")[0]).strip()
    if "#shorts" not in titel.lower():
        titel = titel[:92].rstrip() + " #shorts"
    if len(titel) > 100:
        raise Fehler(f"Der YouTube-Titel hat {len(titel)} Zeichen, erlaubt sind 100.")
    return titel, text


# ---------- Instagram ----------
def ig_konto(token, kanal):
    """Prüft, dass die hinterlegte Konto-ID wirklich zum richtigen Instagram-Konto gehört."""
    if not kanal.get("instagram_id"):
        raise Fehler(f"In kanaele.json fehlt die instagram_id von {kanal['name']}.")
    r = anfrage("GET", f"{IG}/{IG_VERSION}/{kanal['instagram_id']}",
                params={"fields": "username"}, headers=ig_kopf(token)).json()
    if r["username"].lower() != kanal["instagram"].lower():
        raise Fehler(f"Die instagram_id gehört zu @{r['username']}, erwartet ist @{kanal['instagram']}.")
    return kanal["instagram_id"]


def ig_kopf(token):
    return {"Authorization": f"Bearer {token}"}


def ig_vorbereiten(token, uid, drive, clip, text, ki):
    if int(clip.get("size", 0)) > MAX_IG_MB * 1024 * 1024:
        raise Fehler(f"Clip ist größer als {MAX_IG_MB} MB.")
    daten = {"media_type": "REELS", "caption": text, "share_to_feed": "true"}
    if ki:
        daten["is_ai_generated"] = "true"
    try:
        return ig_direkt(token, uid, drive, clip, daten)
    except Fehler as e:
        print(f"Direkter Upload ging nicht ({e}). Ich versuche es über einen kurzen Link.")
    return ig_per_link(token, uid, drive, clip, daten)


def ig_direkt(token, uid, drive, clip, daten):
    """Lädt das Video direkt zu Meta hoch, ohne Link-Freigabe."""
    video = drive.lies(clip["id"])
    cid = anfrage("POST", f"{IG}/{IG_VERSION}/{uid}/media", headers=ig_kopf(token),
                  data={**daten, "upload_type": "resumable"}).json()["id"]
    r = anfrage("POST", f"{IG_UPLOAD}/ig-api-upload/{IG_VERSION}/{cid}", data=video, timeout=900,
                headers={"Authorization": f"OAuth {token}", "offset": "0", "file_size": str(len(video))})
    if not r.json().get("success"):
        raise Fehler(f"Upload abgelehnt: {r.text[:200]}")
    return ig_warten(token, cid)


def ig_per_link(token, uid, drive, clip, daten):
    """Ersatzweg: Meta holt das Video über einen kurz freigegebenen Drive-Link ab."""
    pid = drive.freigeben(clip["id"])
    try:
        link = f"https://drive.usercontent.google.com/download?id={clip['id']}&export=download&confirm=t"
        cid = anfrage("POST", f"{IG}/{IG_VERSION}/{uid}/media", headers=ig_kopf(token),
                      data={**daten, "video_url": link}).json()["id"]
        return ig_warten(token, cid)
    finally:
        try:
            drive.sperren(clip["id"], pid)
        except Fehler as e:
            print(f"::warning::Link-Freigabe von {clip['name']} bitte selbst entfernen: {e}")


def ig_warten(token, cid):
    for _ in range(30):
        time.sleep(POLL)
        s = anfrage("GET", f"{IG}/{IG_VERSION}/{cid}", headers=ig_kopf(token),
                    params={"fields": "status_code,status"}).json()
        if s["status_code"] == "FINISHED":
            return cid
        if s["status_code"] in ("ERROR", "EXPIRED"):
            raise Fehler(f"Instagram konnte das Video nicht verarbeiten: {s.get('status', '')}")
    raise Fehler("Instagram war nach 10 Minuten noch nicht fertig mit dem Video.")


def einmalig(methode, url, **kw):
    """Für das Veröffentlichen selbst: genau EIN Versuch, damit nichts doppelt rausgeht."""
    try:
        r = requests.request(methode, url, **kw)
    except requests.RequestException as e:
        raise Unklar(f"Verbindung abgebrochen ({type(e).__name__})")
    if r.status_code >= 500:
        raise Unklar(f"Serverfehler {r.status_code}")
    if r.status_code >= 400:
        raise Fehler(f"{r.status_code}: {api_text(r)}")
    return r


def ig_veroeffentlichen(token, uid, cid):
    return einmalig("POST", f"{IG}/{IG_VERSION}/{uid}/media_publish",
                    headers=ig_kopf(token), data={"creation_id": cid}, timeout=120).json()["id"]


# ---------- YouTube ----------
def yt_kanal(token, erwartet):
    r = anfrage("GET", f"{GOOGLE}/youtube/v3/channels", params={"part": "id,snippet", "mine": "true"},
                headers={"Authorization": f"Bearer {token}"}).json()
    ids = [k["id"] for k in r.get("items", [])]
    if erwartet not in ids:
        raise Fehler(f"YouTube-Anmeldung gehört zu einem anderen Kanal ({', '.join(ids) or 'keiner'}).")


def yt_start(token, kanal, titel, text, groesse, sichtbar):
    meta = {"snippet": {"title": titel, "description": re.sub(r"[<>]", "", text),
                        "categoryId": kanal["youtube_kategorie"], "defaultLanguage": "de"},
            "status": {"privacyStatus": sichtbar, "selfDeclaredMadeForKids": False,
                       "containsSyntheticMedia": bool(kanal.get("ki_inhalt"))}}
    r = anfrage("POST", f"{GOOGLE}/upload/youtube/v3/videos",
                params={"uploadType": "resumable", "part": "snippet,status"},
                headers={"Authorization": f"Bearer {token}", "X-Upload-Content-Type": "video/mp4",
                         "X-Upload-Content-Length": str(groesse)}, json=meta)
    return r.headers["Location"]


def yt_hochladen(ziel, video):
    r = einmalig("PUT", ziel, data=video, headers={"Content-Type": "video/mp4"}, timeout=900).json()
    return r["id"], r.get("status", {}).get("privacyStatus", "?")


# ---------- Ablauf ----------
def termin(kanal, tag):
    z = kanal.get("uhrzeit_wochenende") if tag.weekday() >= 5 else None
    h, m = map(int, (z or kanal["uhrzeit"]).split(":"))
    return dt.datetime.combine(tag, dt.time(h, m), BERLIN)


def faellig(kanal, t):
    if t.date() < dt.date.fromisoformat(kanal["start"]):
        return False
    return t >= termin(kanal, t.date()) - dt.timedelta(minutes=VORLAUF_MIN)


def offen(tagstand, plattform):
    p = tagstand.get(plattform, {})
    return p.get("status") in (None, "fehler") and p.get("versuche", 0) < MAX_VERSUCHE


def warte_bis(t):
    rest = (t - jetzt()).total_seconds()
    if rest > 0 and not os.environ.get("TEST_JETZT"):
        time.sleep(rest)


def poste_kanal(kanal, g, drive, wurzel, stand):
    t = jetzt()
    name, tag = kanal["name"], t.date().isoformat()
    eintrag = stand.get(f"{name}|{tag}")
    for p in ("instagram", "youtube"):
        if eintrag and eintrag.get(p, {}).get("status") == "laeuft":
            eintrag[p]["status"] = "unklar"
            logge(name, p, eintrag["datei"], "UNKLAR", "Lauf abgebrochen – bitte nachsehen")
            melde_fehler(f"{name}/{p}: Der letzte Lauf brach beim Posten ab. Bitte nachsehen, "
                         "ob der Post online ist.")
            schreibe(STAND, stand)
    if eintrag and not any(offen(eintrag, p) for p in ("instagram", "youtube")):
        aufraeumen(kanal, drive, wurzel, stand, eintrag)
        return True

    basis = drive.ordner(name, wurzel)
    frei, weg = drive.ordner("freigegeben", basis), drive.ordner("hochgeladen", basis)
    dateien = drive.suche(f"'{frei}' in parents")

    alt = [d["name"] for d in dateien if d["name"].lower().endswith(".mp4")
           and (datum_im_namen(d["name"]) or t.date()) < t.date()]
    if alt:
        print(f"::warning::{name}: Termin verpasst, bleibt liegen: {', '.join(alt)}")

    if eintrag:
        clip = next((d for d in dateien if d["id"] == eintrag["id"]), None)
    else:
        schon = {e["id"] for e in stand.values()}
        clip = waehle_clip(dateien, t.date(), schon)
    if not clip:
        melde_fehler(f"{name}: kein Clip für heute im Ordner {name}/freigegeben.")
        return False

    stamm = clip["name"][:-4].lower()
    txt = next((d for d in dateien if d["name"].lower() == stamm + ".txt"), None)
    if not txt:
        melde_fehler(f"{name}: Zu {clip['name']} fehlt die Textdatei {clip['name'][:-4]}.txt.")
        return False
    try:
        titel, text = lies_text(drive.lies(txt["id"]))
    except Fehler as e:
        melde_fehler(f"{name}: {txt['name']}: {e}")
        return False

    eintrag = stand.setdefault(f"{name}|{tag}", {"id": clip["id"], "datei": clip["name"],
                                                 "txt": txt["id"]})

    def schritt(plattform, vorbereiten, raus):
        if not offen(eintrag, plattform):
            return
        p = eintrag.setdefault(plattform, {})
        p["versuche"] = p.get("versuche", 0) + 1
        try:
            v = vorbereiten()
            warte_bis(termin(kanal, t.date()))
            # Erst merken, dann posten: bricht der Lauf jetzt ab, wird nicht doppelt gepostet.
            p["status"] = "laeuft"
            schreibe(STAND, stand)
            sichern(f"{name}: {plattform} startet")
            p["post"], info = raus(v)
            p["status"] = "ok"
            logge(name, plattform, clip["name"], "OK", info)
        except Unklar as e:
            p["status"] = "unklar"
            logge(name, plattform, clip["name"], "UNKLAR", f"{e} – bitte nachsehen, ob der Post da ist")
            melde_fehler(f"{name}/{plattform}: {e}. Bitte nachsehen, ob der Post online ist. "
                         "Ich versuche es nicht nochmal, damit nichts doppelt rausgeht.")
        except (Fehler, KeyError) as e:
            p["status"] = "fehler"
            logge(name, plattform, clip["name"], "FEHLER", str(e))
            melde_fehler(f"{name}/{plattform}: {e} (Versuch {p['versuche']} von {MAX_VERSUCHE})")
        schreibe(STAND, stand)
        sichern(f"{name}: {plattform} {p['status']}")

    def ig_vor():
        token = g["instagram"]
        uid = ig_konto(token, kanal)
        return token, uid, ig_vorbereiten(token, uid, drive, clip, text, kanal.get("ki_inhalt"))

    def yt_vor():
        token = google_token(g, g["youtube"][name])
        yt_kanal(token, kanal["youtube"])
        video = drive.lies(clip["id"])
        return yt_start(token, kanal, titel, text, len(video), "public"), video

    def yt_raus(v):
        vid, sichtbar = yt_hochladen(*v)
        if sichtbar != "public":
            melde_fehler(f"{name}: YouTube-Video {vid} steht auf „{sichtbar}“ statt öffentlich.")
            eintrag["youtube_privat"] = True
        return vid, f"https://youtube.com/shorts/{vid} ({sichtbar})"

    schritt("instagram", ig_vor, lambda v: (ig_veroeffentlichen(*v), ""))
    schritt("youtube", yt_vor, yt_raus)
    aufraeumen(kanal, drive, wurzel, stand, eintrag, frei, weg)
    return all(eintrag.get(p, {}).get("status") == "ok" for p in ("instagram", "youtube")) \
        and not eintrag.get("youtube_privat")


def aufraeumen(kanal, drive, wurzel, stand, e, frei=None, weg=None):
    """Verschiebt einen fertigen Clip samt Textdatei nach „hochgeladen“."""
    if e.get("verschoben") or any(e.get(p, {}).get("status") != "ok" for p in ("instagram", "youtube")):
        return
    if not frei:
        basis = drive.ordner(kanal["name"], wurzel)
        frei, weg = drive.ordner("freigegeben", basis), drive.ordner("hochgeladen", basis)
    try:
        drive.verschiebe(e["id"], frei, weg)
        drive.verschiebe(e["txt"], frei, weg)
        e["verschoben"] = True
        schreibe(STAND, stand)
    except Fehler as x:
        print(f"::warning::{e['datei']} konnte nicht verschoben werden: {x}")


def pruefen(kanaele, g, drive, wurzel):
    gut = True
    for k in kanaele:
        basis = drive.ordner(k["name"], wurzel)
        frei = drive.ordner("freigegeben", basis)
        drive.ordner("hochgeladen", basis)
        dateien = drive.suche(f"'{frei}' in parents")
        namen = {d["name"].lower() for d in dateien}
        clips = [d["name"] for d in dateien if d["name"].lower().endswith(".mp4")]
        ohne = [c for c in clips if c[:-4].lower() + ".txt" not in namen]
        zeile = [f"{len(clips)} Clips bereit"] + ([f"Text fehlt: {', '.join(ohne)}"] if ohne else [])
        for was, test in (
            ("Instagram", lambda: ig_konto(g["instagram"], k)),
            ("YouTube", lambda: yt_kanal(google_token(g, g["youtube"][k["name"]]), k["youtube"]))):
            try:
                test()
                zeile.append(f"{was} OK")
            except (Fehler, KeyError) as e:
                gut = False
                zeile.append(f"{was} FEHLER")
                melde_fehler(f"{k['name']}/{was}: {e}")
        print(f"{k['name']} (Start {k['start']}): " + " | ".join(zeile))
    return gut


def upload_test(kanal, g, drive, wurzel):
    """Lädt den nächsten Clip zu Instagram hoch, ohne ihn zu veröffentlichen, und zu YouTube
    als NICHT GELISTET. Zeigt, ob beide Wege gehen und ob Google das Video auf privat sperrt."""
    frei = drive.ordner("freigegeben", drive.ordner(kanal["name"], wurzel))
    clip = next((d for d in drive.suche(f"'{frei}' in parents") if d["name"].lower().endswith(".mp4")), None)
    if not clip:
        raise Fehler(f"Für den Test muss ein Clip in {kanal['name']}/freigegeben liegen.")
    token = g["instagram"]
    ig_vorbereiten(token, ig_konto(token, kanal), drive, clip, "AutoPost Test", kanal.get("ki_inhalt"))
    print("Instagram: Video hochgeladen und verarbeitet. Es wurde NICHT veröffentlicht.")
    token = google_token(g, g["youtube"][kanal["name"]])
    yt_kanal(token, kanal["youtube"])
    video = drive.lies(clip["id"])
    vid, _ = yt_hochladen(yt_start(token, kanal, "AutoPost Test", "Test", len(video), "unlisted"), video)
    time.sleep(POLL * 6)
    r = anfrage("GET", f"{GOOGLE}/youtube/v3/videos", params={"part": "status", "id": vid},
                headers={"Authorization": f"Bearer {token}"}).json()
    sichtbar = r["items"][0]["status"]["privacyStatus"] if r.get("items") else "nicht gefunden"
    print(f"Testvideo https://youtu.be/{vid} steht auf: {sichtbar}")
    if sichtbar != "unlisted":
        raise Fehler("YouTube sperrt den Upload. Nicht starten, erst klären.")
    print("YouTube-Uploads bleiben sichtbar. Das Testvideo kannst du in YouTube Studio löschen.")
    return True


def main(modus="posten", nur=""):
    cfg = lade(os.path.join(HIER, "kanaele.json"), {})
    kanaele = [k for k in cfg["kanaele"] if not nur or k["name"] == nur]
    if modus == "test" and len(kanaele) != 1:
        raise Fehler("Für den Test bitte genau einen Kanal auswählen.")
    g = lade_geheim()
    stand = lade(STAND, {})
    gut = True

    if modus == "posten":
        kanaele = [k for k in kanaele if faellig(k, jetzt())]
        if not kanaele:
            print("Gerade ist nichts fällig.")
            return gut

    drive = Drive(google_token(g, g["drive"]))
    wurzel = drive.ordner(cfg["ordner"], "root")
    if modus == "pruefen":
        return pruefen(kanaele, g, drive, wurzel)
    if modus == "test":
        return upload_test(kanaele[0], g, drive, wurzel)

    for k in sorted(kanaele, key=lambda k: termin(k, jetzt().date())):
        try:
            gut = poste_kanal(k, g, drive, wurzel, stand) and gut
        except Fehler as e:
            gut = False
            melde_fehler(f"{k['name']}: {e}")
        finally:
            schreibe(STAND, stand)
    sichern("Stand gespeichert")
    return gut


if __name__ == "__main__":
    if os.environ.get("GITHUB_EVENT_NAME") == "schedule" and not os.environ.get("AUTOPOST_GEHEIM"):
        print("Zeitplan läuft. Zugänge sind noch nicht hinterlegt, es wird nichts gepostet.")
        sys.exit(0)
    try:
        ok = main(*(a for a in sys.argv[1:3]))
    except Fehler as e:
        melde_fehler(str(e))
        ok = False
    sys.exit(0 if ok else 1)
