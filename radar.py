# Bağlam Masası — Haber Radarı
# Kaynakları kontrol eder, anahtar kelimeye uyan yeni başlıkları ntfy ile telefona yollar.
# Yapay zekâ kullanmaz, token harcamaz.

import json
import os
import re
import time
import html
from datetime import datetime, timezone, timedelta
from email.utils import parsedate_to_datetime

import feedparser
import requests
import hashlib
import subprocess
import tempfile
import base64
import io
from urllib.parse import quote

KLASOR = os.path.dirname(os.path.abspath(__file__))
DURUM_DOSYASI = os.path.join(KLASOR, "gonderilenler.json")
KAYNAK_DOSYASI = os.path.join(KLASOR, "kaynaklar.txt")
KELIME_DOSYASI = os.path.join(KLASOR, "kelimeler.txt")

NTFY_TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
NTFY_URL = "https://ntfy.sh/"
DEPO = os.environ.get("GITHUB_REPOSITORY", "kdrtnvrd0/haber-radari")
KAPAK_DALI = "kapaklar"     # fotoğrafların tutulduğu dal (paylaşım sayfası buradan okur)
KAPAK_SAKLA = 100           # bu daldaki en yeni kaç fotoğraf saklansın
KAPAK_ADRESI = f"https://raw.githubusercontent.com/{DEPO}/{KAPAK_DALI}/"
PAYLAS_SAYFASI = "https://%s.github.io/%s/" % tuple(DEPO.split("/", 1))
KAPAK_ACIK = True           # haberin fotoğrafından şeritli kapak çizip bildirime ekler
FONT_YOLLARI = ["/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                "/usr/share/fonts/truetype/liberation/LiberationSans-Bold.ttf"]
CLAUDE_ANAHTAR = os.environ.get("CLAUDE_ANAHTAR", "").strip()  # verilirse haberi önce Claude yazar
CLAUDE_MODEL = "claude-sonnet-5-6"
GEMINI_ANAHTAR = os.environ.get("GEMINI_ANAHTAR", "").strip()  # verilirse tweet metnini Gemini yazar (ücretsiz hak)
GEMINI_MODELLER = ["gemini-3.5-flash-lite", "gemini-3.8-flash", "gemini-3.6-flash"]  # güçlü modeller ücretsiz pakette zaman aşımına düşüyor
GEMINI_BEKLEME = 5          # iki istek arası saniye (ücretsiz dakikalık sınırı aşmamak için)
CEVIRI_EPOSTA = os.environ.get("CEVIRI_EPOSTA", "").strip()  # verilirse günlük çeviri hakkı 5.000'den 50.000 karaktere çıkar

TEK_TEK_GONDERIM = 20       # bir çalışmada tek tek gönderilecek en fazla haber
GUNLUK_SINIR = 200          # ntfy.sh ücretsiz sınırı 250; altında kalıyoruz
EN_ESKI_SAAT = 12           # bundan eski haberler gönderilmez
HATIRLAMA_GUN = 4           # gönderilenler listesi kaç gün tutulur
BENZER_SAAT = 24            # aynı olay bu kadar saat içinde başka kaynaktan gelirse tekrar gönderilmez
BENZERLIK_ESIGI = 0.6       # başlıkların ne kadar benzer olunca "aynı haber" sayılacağı
HATA_UYARI_SAYISI = 18      # bir kaynak art arda bu kadar çalışmada (~3 saat) bozuksa uyar

TR = timezone(timedelta(hours=3))
UA = {"User-Agent": "Mozilla/5.0 (BaglamMasasi HaberRadari)"}

HARF = str.maketrans("çğıöşüâîûÇĞÖŞÜÂÎÛ", "cgiosuaiuCGOSUAIU")


def sadelestir(metin):
    """Büyük-küçük harf ve Türkçe karakter farkını yok eder: 'Gazze'DE' -> 'gazze'de'."""
    metin = metin.replace("İ", "i").replace("I", "ı")
    metin = metin.lower().translate(HARF)
    return metin


def buyuk_harf(metin):
    """Türkçeye uygun büyük harf: 'İsrail Gazze'de' -> 'İSRAİL GAZZE'DE'."""
    return metin.replace("i", "İ").replace("ı", "I").upper()


DOLGU = set("""bir ile icin ve veya da de ki mi bu su o son dakika cok sayida kisi etti
etmek oldu olan olarak gibi daha kadar ise ancak ama yeni tarafindan uzerine sonrasi
the and of in to for on at by with from after over says said as is are was a an""".split())


def kokler(baslik):
    """Başlığı karşılaştırmak için kelime köklerine ayırır (kabaca: her kelimenin ilk 5 harfi)."""
    kelimeler = re.findall(r"[a-z0-9]+", sadelestir(baslik))
    return {k[:5] for k in kelimeler if len(k) >= 3 and k not in DOLGU}


def benzer_mi(a, b):
    ortak = len(a & b)
    if ortak < 3:  # en az 3 ortak kelime yoksa farklı haber say
        return False
    return ortak / min(len(a), len(b)) >= BENZERLIK_ESIGI


def kelimeleri_oku():
    desenler = []
    with open(KELIME_DOSYASI, encoding="utf-8") as f:
        for satir in f:
            satir = satir.strip()
            if not satir or satir.startswith("#"):
                continue
            tam = satir.startswith("=")
            k = sadelestir(satir.lstrip("=").strip())
            bas = r"(?<![a-z0-9])" + re.escape(k)
            # "=" ile başlayanlar ve 3 harf altı kelimeler ("zam" gibi) tam kelime aranır
            if tam or len(k) <= 3:
                bas += r"(?![a-z0-9])"
            desenler.append((satir.lstrip("="), re.compile(bas)))
    return desenler


def kaynaklari_oku():
    kaynaklar = []
    with open(KAYNAK_DOSYASI, encoding="utf-8") as f:
        for satir in f:
            satir = satir.strip()
            if not satir or satir.startswith("#"):
                continue
            parca = [p.strip() for p in satir.split("|")]
            if len(parca) not in (3, 4):
                print("Anlaşılmayan satır atlandı:", satir)
                continue
            dil = parca[3].lower() if len(parca) == 4 else "tr"
            kaynaklar.append({"ad": parca[0], "tur": parca[1].lower(), "url": parca[2], "dil": dil})
    return kaynaklar


def tarih_coz(deger):
    if not deger:
        return None
    try:
        t = parsedate_to_datetime(deger)
    except Exception:
        try:
            t = datetime.fromisoformat(deger.replace("Z", "+00:00"))
        except Exception:
            return None
    if t.tzinfo is None:
        t = t.replace(tzinfo=TR)
    return t


def getir(url):
    r = requests.get(url, headers=UA, timeout=20)
    r.raise_for_status()
    return r.content


def ozet_cikar(metin, baslik, sinir=170):
    """RSS açıklamasından kısa bir özet çıkarır: HTML temizlenir, ilk bir iki cümle alınır."""
    if not metin:
        return ""
    metin = re.sub(r"<[^>]+>", " ", metin)
    metin = html.unescape(re.sub(r"\s+", " ", metin)).strip()
    if not metin or sadelestir(metin)[:60] == sadelestir(baslik)[:60]:
        return ""
    cumleler = re.split(r"(?<=[.!?])\s+", metin)
    ozet = ""
    for c in cumleler:
        if len(ozet) + len(c) > sinir and ozet:
            break
        ozet = (ozet + " " + c).strip()
    if len(ozet) > sinir:
        ozet = ozet[:sinir].rsplit(" ", 1)[0] + "…"
    return ozet


def rss_resim(e, ham):
    """RSS kaydındaki haber fotoğrafının adresini bulur (yoksa None)."""
    try:
        for alan in ("media_content", "media_thumbnail"):
            for m in e.get(alan) or []:
                if m.get("url") and (alan == "media_thumbnail" or "image" in (m.get("type") or m.get("medium") or "image")):
                    return m["url"]
        for l in (e.get("enclosures") or []) + (e.get("links") or []):
            if "image" in (l.get("type") or "") and l.get("href"):
                return l["href"]
        for alan in ("image",):
            v = e.get(alan)
            if isinstance(v, dict) and v.get("href"):
                return v["href"]
            if isinstance(v, str) and v.startswith("http"):
                return v
        m = re.search(r'<img[^>]+src=["\']([^"\']+)', ham or "")
        if m:
            return html.unescape(m.group(1))
    except Exception:
        pass
    return None


def rss_oku(kaynak):
    veri = feedparser.parse(getir(kaynak["url"]))
    if not veri.entries:
        raise ValueError("RSS boş geldi")
    haberler = []
    for e in veri.entries:
        baslik = html.unescape(e.get("title", "")).strip()
        link = e.get("link", "").strip()
        if not baslik or not link:
            continue
        tarih = tarih_coz(e.get("published") or e.get("updated"))
        ham = e.get("summary") or e.get("description") or ""
        ozet = ozet_cikar(ham, baslik)
        haberler.append({"baslik": baslik, "link": link, "tarih": tarih, "ozet": ozet, "resim": rss_resim(e, ham)})
    return haberler


def sitemap_oku(kaynak):
    """Google haber site haritası (news:title alanı olan) okur. Haksöz bu yolla takip ediliyor."""
    metin = getir(kaynak["url"]).decode("utf-8", "replace")
    haberler = []
    for blok in re.findall(r"<url>(.*?)</url>", metin, re.S):
        loc = re.search(r"<loc>\s*(.*?)\s*</loc>", blok, re.S)
        baslik = re.search(r"<news:title>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</news:title>", blok, re.S)
        tarih = re.search(r"<news:publication_date>\s*(.*?)\s*</news:publication_date>", blok, re.S)
        if loc and baslik:
            haberler.append({
                "baslik": html.unescape(baslik.group(1)).strip(),
                "link": html.unescape(loc.group(1)).strip(),
                "tarih": tarih_coz(tarih.group(1)) if tarih else None,
                "resim": (lambda m: html.unescape(m.group(1)).strip() if m else None)(
                    re.search(r"<image:loc>\s*(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?\s*</image:loc>", blok, re.S)),
            })
    if not haberler:
        raise ValueError("Site haritasında haber bulunamadı")
    return haberler


def ilkha_oku(kaynak):
    """İLKHA'nın RSS'i yok; ana sayfadaki haber linkleri okunur. Site tasarımı değişirse bozulabilir."""
    metin = getir(kaynak["url"]).decode("utf-8", "replace")
    desen = re.compile(
        r'<a[^>]+href="((?:https://ilkha\.com)?/[a-z-]+/[a-z0-9-]+-(\d{5,}))"[^>]*>(.*?)</a>', re.S
    )
    gorulen = {}
    for href, no, ic in desen.findall(metin):
        link = href if href.startswith("http") else "https://ilkha.com" + href
        baslik = re.sub(r"<[^>]+>", " ", ic)
        baslik = html.unescape(re.sub(r"\s+", " ", baslik)).strip()
        if len(baslik) < 15:  # resim linki vb. ise linkteki yazıdan başlık türet
            baslik = gorulen.get(no, {}).get("baslik") or link.rsplit("/", 1)[-1].rsplit("-", 1)[0].replace("-", " ").capitalize()
        if no not in gorulen or len(baslik) > len(gorulen[no]["baslik"]):
            gorulen[no] = {"baslik": baslik, "link": link, "tarih": None}
    if not gorulen:
        raise ValueError("Ana sayfada haber linki bulunamadı")
    return list(gorulen.values())


OKUYUCULAR = {"rss": rss_oku, "sitemap": sitemap_oku, "ilkha": ilkha_oku}


def durum_oku():
    if os.path.exists(DURUM_DOSYASI):
        with open(DURUM_DOSYASI, encoding="utf-8") as f:
            return json.load(f)
    return {}


def durum_yaz(durum):
    with open(DURUM_DOSYASI, "w", encoding="utf-8") as f:
        json.dump(durum, f, ensure_ascii=False, indent=0, sort_keys=True)


def anahtar(link):
    return re.sub(r"[?#].*$", "", link).rstrip("/").lower()


def cevir(metin, dil):
    """Yabancı başlığı ücretsiz MyMemory servisiyle Türkçeye çevirir. Olmazsa None döner."""
    try:
        r = requests.get(
            "https://api.mymemory.translated.net/get",
            params={"q": metin[:450], "langpair": f"{dil}|tr", **({"de": CEVIRI_EPOSTA} if CEVIRI_EPOSTA else {})},
            timeout=15,
        )
        veri = r.json()
        ceviri = (veri.get("responseData") or {}).get("translatedText") or ""
        if veri.get("quotaFinished") or veri.get("responseStatus") != 200 or not ceviri:
            print("Çeviri yapılamadı:", veri.get("responseDetails"))
            return None
        if ceviri.upper().startswith("MYMEMORY WARNING"):
            print("Çeviri kotası doldu.")
            return None
        return html.unescape(ceviri).strip()
    except Exception as hata:
        print("Çeviri hatası:", hata)
        return None


def hazirla(h, ozetsiz=False):
    """Bildirim başlığını ve altındaki metni hazırlar; yabancı haberleri çevirir."""
    baslik, ozet, not_ = h["baslik"], ("" if ozetsiz else h.get("ozet", "")), ""
    if h.get("dil", "tr") != "tr":
        ceviri = cevir(baslik, h["dil"])
        if ceviri:
            baslik = ceviri
            not_ = " (otomatik çeviri)"
            if ozet and CEVIRI_EPOSTA:  # özet sadece e-posta tanımlıysa (yüksek çeviri hakkı) çevrilir
                ozet = cevir(ozet, h["dil"]) or ""
            else:
                ozet = ""
            bas = "" + buyuk_harf(baslik)
        else:
            ozet = ""
            bas = "" + baslik.upper()
    else:
        bas = "" + buyuk_harf(baslik)
    govde = (ozet + "\n" if ozet else "") + f'Kaynak: {h["kaynak"]}{not_}'
    return bas, govde, tweet_metni(bas, ozet)


def x_uzunluk(metin):
    """X'in karakter sayımına yakın hesap: emoji gibi özel karakterler 2 sayılır."""
    return sum(2 if ord(c) > 0x2FFF else 1 for c in metin)


def tweet_metni(bas, ozet, sinir=275):
    """Bildirimdeki 'X'te paylaş' düğmesi için hazır tweet: başlık + boş satır + kısa özet, linksiz."""
    if ozet:                           # tweette yalnız haber metni olur, başlık konmaz
        if x_uzunluk(ozet) <= 280:
            return ozet
        parca = ozet[:277]
        nokta = parca.rfind(". ")
        return parca[:nokta + 1] if nokta > 60 else parca.rsplit(" ", 1)[0] + "..."
    if x_uzunluk(bas) > sinir:
        bas = bas[:sinir - 3].rsplit(" ", 1)[0] + "..."
    if not ozet:
        return bas
    kalan = sinir - x_uzunluk(bas) - 2
    if kalan < 40:
        return bas
    if x_uzunluk(ozet) > kalan:
        parca = ozet[:kalan]
        nokta = parca.rfind(". ")
        if nokta > 40:
            ozet = parca[:nokta + 1]
        else:
            ozet = parca[:kalan - 3].rsplit(" ", 1)[0] + "..."
    return bas + "\n\n" + ozet


GEMINI_TALIMAT = """Sen Tebeyyün Haber adlı İslami haber sayfasının editörüsün. Sana bir haberin başlığı ve kısa özeti verilecek. Bunlardan X (Twitter) için Türkçe kısa bir haber metni yaz.

Kurallar:
- Başlığı ve metni KENDİ cümlelerinle yeniden yaz. Kaynağın başlığını ve cümlelerini aynen kopyalama; kelime sırasını, cümle yapısını ve mümkün olan kelimeleri değiştir. Ama bilgiyi (kim, ne, nerede, kaç kişi) değiştirme.
- Yazım ve imla kurallarına tam uy: özel adlar büyük harfle başlar, ekler kesme işaretiyle ayrılır, noktalama doğru olur.
- SADECE verilen bilgiyi kullan. Verilmeyen hiçbir bilgi, rakam, isim, yer, tarih veya yorum ekleme. Emin olmadığın şeyi yazma.
- Kaynak yabancı dildeyse Türkçeye çevirerek yaz.
- "baslik": tek satır, çoğu zaman "OLAY: AYRINTI" yapısında, en fazla 80 karakter. Emoji koyma. Normal yazımla ve Türkçe harflerle (ç ğ ı İ ö ş ü) yaz; tamamını büyük harfle yazma. Başlıkta olmayan bir iddia ekleme.
- Kaynaktaki "bildirildi", "iddia edildi", "öne sürüldü", "açıkladı" gibi kayıtları koru; iddiayı kesinleşmiş bilgi gibi yazma.
- "metin": HER ZAMAN yaz, boş bırakma. 2-3 kısa paragraf, her paragraf 1-2 cümle, paragraflar arasında boş satır. Önce ne oldu/nerede, sonra kim açıkladı, sonra ayrıntı. Tweette yalnızca bu metin yer alacak, başlık konmayacak; bu yüzden metin tek başına anlaşılır olsun, ilk cümle haberin özünü (ne oldu, nerede) versin ve başlıktaki cümleyi tekrarlamasın. Metnin toplamı (paragraf aralarındaki boş satırlar dahil) 240 ile 275 karakter arasında olsun; 280 karakteri kesinlikle geçmesin. Kaynakta yeterli bilgi yoksa metni uzatmak için aynı bilgiyi başka sözlerle tekrarlama, yorum ya da dolgu cümlesi ekleme; o durumda metin kısa kalsın. Ayrıntıyı "Haberin metninden bölüm" kısmından al.
- Sade haber dili. Hashtag, link, dua, teşekkür, kaynak adı yazma.
- Türkçe harfleri (ç, ğ, ı, İ, ö, ş, ü) mutlaka doğru yaz; "Turkiye", "Buyukelci" gibi Türkçe harfsiz yazım kesinlikle yasak. Yalnızca şapkalı a, i, u (â, î, û) yerine düz a, i, u yaz. "mensup" kelimesini kullanma.
- Kelime seçimi: yalnızca İsrail ordusu/askerleri için "işgal güçleri"; devlet olarak İsrail için "işgalci İsrail" (devletin yerine "işgal güçleri" yazma); Afganistan yönetimi/Taliban için "Afganistan İslam Emirliği"; Doğu Türkistan/Uygur haberlerinde Çin için "zalim Çin yönetimi".
- Özet ve metin bölümü hiç verilmemişse, yalnızca başlıktaki bilgiyi bir iki cümleyle açarak yaz; bilgi uydurma.

- "kadin_var": Ekte fotoğraf varsa dikkatle bak. Fotoğrafta kadın ya da kız çocuğu görünüyorsa (yüzü, saçı, eli ya da bedeni; uzakta, kalabalıkta, arka planda, afişte ya da ekranda olsa bile) true yaz. Kesinlikle hiç kadın yoksa false yaz. Emin değilsen true yaz. Fotoğraf eklenmemişse true yaz.

Yalnızca şu JSON'u döndür: {"baslik": "...", "metin": "...", "kadin_var": true}"""

SAPKA = str.maketrans("âîûÂÎÛ", "aiuAİU")
gemini_durdu = False
gemini_bitti = set()
gemini_ariza = {}
gemini_model = None


def metni_isle(h, veri, kucuk, kim):
    """Modelin verdiği başlık/metni denetler, tweet metnini kurar. Türkçe harfsizse "TURKCESIZ" döner."""
    baslik = re.sub(r"\s+", " ", str(veri.get("baslik", ""))).strip().translate(SAPKA)
    metin = str(veri.get("metin", "")).strip().translate(SAPKA)
    h["kadin_var"] = bool(veri.get("kadin_var", True)) if kucuk else True
    if len(baslik) < 10:
        return None
    if len(baslik + metin) > 50 and not any(c in (baslik + metin) for c in "çğıöşüÇĞİÖŞÜ"):
        print(kim, "Türkçe harfsiz yazdı.")
        return "TURKCESIZ"
    bas = buyuk_harf(baslik.rstrip("."))
    h["g_baslik"] = bas
    paragraflar = [re.sub(r"\s+", " ", p).strip() for p in re.split(r"\n\s*\n", metin) if p.strip()]
    h["g_metin"] = " ".join(paragraflar)
    tweet = ""                     # tweette başlık yok, yalnız haber metni var
    for p in paragraflar:          # sığdığı kadar paragraf ekle
        if x_uzunluk(tweet) + 2 + x_uzunluk(p) > 278:
            ilk = re.split(r"(?<=[.!?])\s+", p)[0]   # paragraf sığmıyorsa ilk cümlesini dene
            if ilk != p and len(ilk) > 30 and x_uzunluk(tweet) + 2 + x_uzunluk(ilk) <= 278:
                tweet += "\n\n" + ilk
            break
        tweet += "\n\n" + p
    tweet = tweet.strip() or bas
    if x_uzunluk(tweet) > 280:
        return None
    print(kim, "yazdı -", x_uzunluk(tweet), "karakter")
    return tweet


CLAUDE_EK = """

Ek kurallar: Sana haberin daha uzun metni verildi; içinden en önemli ayrıntıları seç. Yazdıktan sonra metnindeki her rakamı, ismi, yeri ve iddiayı kaynak metinle tek tek karşılaştır; kaynakta olmayan ya da emin olmadığın her şeyi çıkar. Cevap olarak yalnızca JSON ver, başına ya da sonuna başka hiçbir şey yazma."""
claude_durdu = False
claude_ariza = 0


def claude_yaz(girdi, kucuk):
    """Haberi Claude'a yazdırır (Max üyeliğinin API kredisiyle). JSON sözlüğü ya da None döner."""
    global claude_durdu, claude_ariza
    if not CLAUDE_ANAHTAR or claude_durdu:
        return None
    icerik = []
    if kucuk:
        icerik.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg",
                                                    "data": base64.b64encode(kucuk).decode("ascii")}})
    icerik.append({"type": "text", "text": girdi})
    govde = {"model": CLAUDE_MODEL, "max_tokens": 3000, "system": GEMINI_TALIMAT + CLAUDE_EK,
             "messages": [{"role": "user", "content": icerik}], "output_config": {"effort": "low"}}
    for _ in range(2):
        try:
            r = requests.post("https://api.anthropic.com/v1/messages", json=govde, timeout=60,
                              headers={"x-api-key": CLAUDE_ANAHTAR, "anthropic-version": "2023-06-01",
                                       "content-type": "application/json"})
            if r.status_code == 400 and "output_config" in govde and "output_config" in r.text:
                govde.pop("output_config")      # bu ayar kabul edilmediyse ayarsız bir kez daha dene
                continue
            if r.status_code != 200:
                print("Claude cevap vermedi:", r.status_code, r.text[:200])
                claude_ariza += 1
                if r.status_code in (400, 401, 403) or claude_ariza >= 3:   # anahtar/kredi sorunu ya da üst üste arıza
                    claude_durdu = True
                return None
            yazi = "".join(b.get("text", "") for b in r.json().get("content", []) if b.get("type") == "text")
            m = re.search(r"\{.*\}", yazi, re.S)
            return json.loads(m.group(0))
        except Exception as hata:
            print("Claude hatası:", str(hata)[:150])
            claude_ariza += 1
            if claude_ariza >= 3:
                claude_durdu = True
            return None
    return None


def gemini_tweet(h):
    """Haberi önce Claude'a, olmazsa Gemini'ye yazdırır; tweet metnini döner. Olmazsa None (eski yöntem)."""
    global gemini_durdu, gemini_model
    if not (CLAUDE_ANAHTAR or GEMINI_ANAHTAR):
        return None
    ek = sayfa_bilgi(h, 6000 if CLAUDE_ANAHTAR else 1200)
    if not h.get("ozet") and ek:      # kaynak özet vermediyse sayfadaki tanıtım cümlesi özet sayılır
        h["ozet"] = ozet_cikar(ek, h["baslik"], sinir=230)
    girdi = (f'Başlık: {h["baslik"]}\nÖzet: {h.get("ozet") or "(yok)"}\n'
             f'Haberin metninden bölüm: {ek or "(yok)"}\nHaber dili: {h.get("dil", "tr")}')
    govde = {
        "systemInstruction": {"parts": [{"text": GEMINI_TALIMAT}]},
        "contents": [{"role": "user", "parts": [{"text": girdi}]}],
        "generationConfig": {"temperature": 0.2, "responseMimeType": "application/json", "maxOutputTokens": 600},
    }
    kucuk = foto_kucult(h)     # fotoğrafı da gönder: içinde kadın var mı diye baktırılır
    if kucuk:
        govde["contents"][0]["parts"].append(
            {"inline_data": {"mime_type": "image/jpeg", "data": base64.b64encode(kucuk).decode("ascii")}})
    veri = claude_yaz(girdi, kucuk)
    if veri:
        tweet = metni_isle(h, veri, kucuk, "Claude")
        if tweet and tweet != "TURKCESIZ":
            return tweet
    if not GEMINI_ANAHTAR or gemini_durdu:
        return None
    for model in ([gemini_model] if gemini_model else []) + [m for m in GEMINI_MODELLER if m != gemini_model]:
        if model in gemini_bitti:
            continue
        try:
            r = requests.post(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                headers={"x-goog-api-key": GEMINI_ANAHTAR}, json=govde, timeout=25)
            if r.status_code == 404 or r.status_code >= 500:   # model yok ya da geçici arıza: sıradakini dene
                print("Gemini", model, "cevap vermedi:", r.status_code)
                gemini_ariza[model] = gemini_ariza.get(model, 0) + 1
                if gemini_ariza[model] >= 2:
                    gemini_bitti.add(model)
                continue
            if r.status_code == 429:      # bu modelin hakkı doldu: bu çalışmada onu atla, sıradakine geç
                print("Gemini", model, "hakkı doldu (429), sıradaki model deneniyor.")
                gemini_bitti.add(model)
                if gemini_model == model:
                    gemini_model = None
                continue
            if r.status_code in (400, 401, 403):
                print("Gemini isteği kabul edilmedi:", r.status_code, r.text[:200])
                gemini_durdu = True
                return None
            r.raise_for_status()
            gemini_model = model
            yazi = r.json()["candidates"][0]["content"]["parts"][0]["text"]
            veri = json.loads(re.sub(r"^```(?:json)?|```$", "", yazi.strip()).strip())
            tweet = metni_isle(h, veri, kucuk, "Gemini " + model)
            if tweet == "TURKCESIZ":
                continue
            return tweet
        except Exception as hata:      # zaman aşımı vb.: model iki kez takılırsa bu çalışmada bırakılır
            print("Gemini hatası:", model, str(hata)[:120])
            gemini_ariza[model] = gemini_ariza.get(model, 0) + 1
            if gemini_ariza[model] >= 2:
                gemini_bitti.add(model)
            continue
        finally:
            time.sleep(GEMINI_BEKLEME)
    gemini_durdu = all(m in gemini_bitti for m in GEMINI_MODELLER)
    print("Bu haber için Gemini cevap vermedi.")
    return None


def sayfa_al(h):
    """Haberin kendi sayfasını bir kez indirir (kapak resmi ve ek bilgi için); olmazsa boş metin."""
    if "_sayfa" not in h:
        try:
            h["_sayfa"] = getir(h["link"]).decode("utf-8", "replace")[:400000]
        except Exception as hata:
            print("Haber sayfası okunamadı:", str(hata)[:120])
            h["_sayfa"] = ""
    return h["_sayfa"]


def sayfa_bilgi(h, sinir=1200):
    """Haber sayfasından tanıtım cümlesini ve ilk paragrafları çıkarır (Gemini'ye malzeme)."""
    sayfa = sayfa_al(h)
    if not sayfa:
        return ""
    parcalar = []
    m = (re.search(r'<meta[^>]+(?:property|name)=["\'](?:og:description|description)["\'][^>]+content=["\']([^"\']{30,})', sayfa)
         or re.search(r'<meta[^>]+content=["\']([^"\']{30,})["\'][^>]+(?:property|name)=["\'](?:og:description|description)["\']', sayfa))
    if m:
        parcalar.append(html.unescape(m.group(1)).strip())
    govde = re.sub(r"(?is)<(script|style|nav|header|footer|aside|form|figure)[^>]*>.*?</\1>", " ", sayfa)
    for p in re.findall(r"(?is)<p[^>]*>(.*?)</p>", govde):
        t = html.unescape(re.sub(r"<[^>]+>", " ", p))
        t = re.sub(r"\s+", " ", t).strip()
        if len(t) >= 80 and t not in parcalar and sum(len(x) for x in parcalar) < sinir:
            parcalar.append(t)
    return " ".join(parcalar)[:sinir]


def resim_indir(h):
    """Haberin fotoğrafını indirir: önce RSS'teki adres, yoksa haber sayfasındaki kapak resmi (og:image)."""
    adres = h.get("resim")
    if not adres:
        try:
            sayfa = sayfa_al(h)
            m = (re.search(r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)', sayfa)
                 or re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']', sayfa))
            adres = html.unescape(m.group(1)) if m else None
        except Exception as hata:
            print("Haber sayfası okunamadı (kapak):", str(hata)[:120])
    if not adres:
        return None
    if adres.startswith("//"):
        adres = "https:" + adres
    veri = getir(adres)
    return veri if 5000 < len(veri) < 8_000_000 else None


def kapak_ciz(resim):
    """Haberin fotoğrafını olduğu gibi (yazısız, şeritsiz) uygun boyutta JPEG yapar."""
    from PIL import Image, ImageOps
    foto = ImageOps.exif_transpose(Image.open(io.BytesIO(resim))).convert("RGB")
    if foto.width < 400 or foto.height < 220:
        raise ValueError("fotoğraf çok küçük")
    foto.thumbnail((1600, 1600), Image.LANCZOS)
    cikti = io.BytesIO()
    foto.save(cikti, "JPEG", quality=84)
    return cikti.getvalue()


def kapak_yayinla(dosyalar):
    """Fotoğrafları deponun 'kapaklar' dalına koyar ki paylaşım sayfası onları açabilsin. Olmazsa False."""
    if not dosyalar or not os.environ.get("GITHUB_ACTIONS"):
        return False

    def git(*a, cwd=None, kontrol=True):
        return subprocess.run(["git", "-c", "user.name=haber-radari",
                               "-c", "user.email=41898282+github-actions[bot]@users.noreply.github.com", *a],
                              cwd=cwd, check=kontrol, capture_output=True, text=True, timeout=150)
    try:
        yer = tempfile.mkdtemp(prefix="kapak-")
        git("worktree", "add", "--detach", "-f", yer)
        git("checkout", "--orphan", "kapak-%d" % int(time.time() * 1000), cwd=yer)
        git("rm", "-rf", "-q", "--ignore-unmatch", ".", cwd=yer)
        if git("fetch", "--depth=1", "origin", KAPAK_DALI, cwd=yer, kontrol=False).returncode == 0:
            git("checkout", "FETCH_HEAD", "--", ".", cwd=yer, kontrol=False)
        for ad, veri in dosyalar.items():
            with open(os.path.join(yer, ad), "wb") as f:
                f.write(veri)
        hepsi = sorted(f for f in os.listdir(yer) if f.endswith(".jpg"))
        for f in hepsi[:-KAPAK_SAKLA]:
            os.remove(os.path.join(yer, f))
        git("add", "-A", cwd=yer)
        git("commit", "-q", "-m", "kapaklar", cwd=yer)
        git("push", "-f", "-q", "origin", "HEAD:refs/heads/" + KAPAK_DALI, cwd=yer)
        return True
    except subprocess.CalledProcessError as hata:
        print("Fotoğraflar yayınlanamadı:", (hata.stderr or str(hata))[-300:])
    except Exception as hata:
        print("Fotoğraflar yayınlanamadı:", str(hata)[:200])
    return False


def kapak_hazirla(h, bas):
    """Haber için kapak resmi üretir; olmazsa None (bildirim resimsiz gider)."""
    if not KAPAK_ACIK or not h.get("_foto"):
        return None
    if h.get("kadin_var", True):   # Gemini "kadın yok" demedikçe fotoğraf gönderilmez
        print("Fotoğraf gönderilmedi (kadın görünüyor ya da kontrol edilemedi):", h["kaynak"])
        return None
    try:
        return kapak_ciz(h["_foto"])
    except Exception as hata:
        print("Kapak çizilemedi:", str(hata)[:160])
        return None


def foto_kucult(h):
    """Haberin fotoğrafını indirir (h["_foto"]) ve Gemini'ye baktırmak için küçük bir kopyasını döner."""
    if not KAPAK_ACIK:
        return None
    try:
        h["_foto"] = resim_indir(h)
        if not h["_foto"]:
            print("Fotoğraf bulunamadı:", h["kaynak"])
            return None
        from PIL import Image, ImageOps
        f = ImageOps.exif_transpose(Image.open(io.BytesIO(h["_foto"]))).convert("RGB")
        f.thumbnail((1024, 1024))
        cikti = io.BytesIO()
        f.save(cikti, "JPEG", quality=80)
        return cikti.getvalue()
    except Exception as hata:
        print("Fotoğraf okunamadı:", str(hata)[:160])
        h["_foto"] = None
        return None


def b64_baslik(metin):
    """ntfy'a Türkçe karakterli başlık/mesajı HTTP başlığında güvenle taşır (RFC 2047)."""
    return "=?UTF-8?B?" + base64.b64encode(metin.encode("utf-8")).decode("ascii") + "?="


def gonder(baslik, mesaj, link=None, oncelik=3, tweet=None, kapak=None, paylas=None):
    if not NTFY_TOPIC:
        print("[NTFY_TOPIC yok, gönderilmedi]", baslik, "|", mesaj)
        return True
    veri = {"topic": NTFY_TOPIC, "title": baslik[:250], "message": mesaj[:3800], "priority": oncelik}
    if link:
        veri["click"] = link
    if tweet:   # fotoğraf varsa iki düğme: yazıyla doğrudan X, ya da fotoğraflı paylaşım sayfası
        veri["actions"] = [{"action": "view", "label": "X (yazı)" if paylas else "X'te paylaş", "clear": True,
                            "url": "https://x.com/intent/post?text=" + quote(tweet, safe="")}]
        if paylas:
            veri["actions"].append({"action": "view", "label": "X (fotoğraflı)", "clear": True, "url": paylas})
    if kapak:  # resimli gönderim: olmazsa aşağıda resimsiz yeniden denenir
        try:
            basliklar = {"Title": b64_baslik(veri["title"]), "Message": b64_baslik(veri["message"]),
                         "Priority": str(oncelik), "Filename": "kapak.jpg"}
            if link:
                basliklar["Click"] = link
            if tweet:
                basliklar["Actions"] = json.dumps(veri["actions"], ensure_ascii=True)
            r = requests.put(NTFY_URL + NTFY_TOPIC, data=kapak, headers=basliklar, timeout=40)
            if r.status_code == 200:
                return True
            print("Kapaklı gönderim olmadı:", r.status_code, r.text[:150])
            if r.status_code == 429:      # bildirim servisinin sınırı: resimsiz denemek de boşuna
                return False
        except Exception as hata:
            print("Kapaklı gönderim hatası:", str(hata)[:150])
    try:
        r = requests.post(NTFY_URL, json=veri, timeout=20)
        if r.status_code == 429:
            print("ntfy sınırına takıldı (429).")
            return False
        r.raise_for_status()
        return True
    except Exception as hata:
        print("Gönderim hatası:", hata)
        return False


def main():
    durum = durum_oku()
    ilk_calisma = not durum.get("kuruldu")
    gorulen = durum.setdefault("gorulen", {})
    hatalar = durum.setdefault("hatalar", {})
    basliklar = durum.setdefault("basliklar", [])
    bugun = datetime.now(TR).strftime("%Y-%m-%d")
    gunluk = durum.setdefault("gunluk", {"tarih": bugun, "sayi": 0})
    if gunluk.get("tarih") != bugun:
        gunluk.update({"tarih": bugun, "sayi": 0})

    kelimeler = kelimeleri_oku()
    kaynaklar = kaynaklari_oku()
    simdi = time.time()
    sinir_tarih = datetime.now(timezone.utc) - timedelta(hours=EN_ESKI_SAAT)

    yeniler = []
    calisan = 0
    for k in kaynaklar:
        okuyucu = OKUYUCULAR.get(k["tur"])
        if not okuyucu:
            print("Bilinmeyen tür:", k)
            continue
        try:
            haberler = okuyucu(k)
            calisan += 1
            if hatalar.get(k["ad"], 0) >= HATA_UYARI_SAYISI and not ilk_calisma:
                gonder("✅ Kaynak düzeldi", f'{k["ad"]} yeniden okunabiliyor.', oncelik=2)
            hatalar.pop(k["ad"], None)
        except Exception as hata:
            hatalar[k["ad"]] = hatalar.get(k["ad"], 0) + 1
            print(f'{k["ad"]} okunamadı ({hatalar[k["ad"]]}. kez):', hata)
            if hatalar[k["ad"]] == HATA_UYARI_SAYISI:
                gonder("⚠️ Kaynak okunamıyor", f'{k["ad"]} yaklaşık 3 saattir okunamıyor. Adresi değişmiş olabilir.', oncelik=2)
            continue

        for h in haberler:
            key = anahtar(h["link"])
            if key in gorulen:
                continue
            gorulen[key] = simdi
            if ilk_calisma:
                continue
            if h["tarih"] and h["tarih"] < sinir_tarih:
                continue
            metin = sadelestir(h["baslik"])
            eslesen = [ad for ad, desen in kelimeler if desen.search(metin)]
            if not eslesen:
                continue
            kok = kokler(h["baslik"]) if k["dil"] == "tr" else set()
            if kok and any(benzer_mi(kok, set(onceki)) for onceki, _ in basliklar):
                print("Benzer haber zaten gönderildi, atlandı:", h["baslik"])
                continue
            if kok:
                basliklar.append([sorted(kok), simdi])
            yeniler.append({**h, "kaynak": k["ad"], "dil": k["dil"], "kelime": eslesen[0]})

    if ilk_calisma:
        durum["kuruldu"] = True
        gonder("📡 Haber Radarı kuruldu",
               f"{calisan}/{len(kaynaklar)} kaynak okunabiliyor. Bundan sonra anahtar kelimene uyan yeni başlıklar buraya düşecek.",
               oncelik=3)
    else:
        kalan_hak = GUNLUK_SINIR - gunluk["sayi"]
        tek_tek = yeniler[:min(TEK_TEK_GONDERIM, max(kalan_hak, 0))]
        fazlasi = yeniler[len(tek_tek):]
        hazir, gonderilemeyen = [], 0
        for h in tek_tek:
            g = gemini_tweet(h)
            if g:   # başlığı ve metni Gemini yeniden yazdı (yabancı haberde çeviriyi de o yaptı)
                bas, tweet = h["g_baslik"], g
                ceviri = " (otomatik çeviri)" if h.get("dil", "tr") != "tr" else ""
                alt = (h["g_metin"] + "\n" if h.get("g_metin") else "") + f'Kaynak: {h["kaynak"]}{ceviri}'
            else:
                bas, alt, tweet = hazirla(h)
                tweet = g or tweet
            kapak = kapak_hazirla(h, bas)
            ad = f'{int(simdi)}-{hashlib.md5(h["link"].encode()).hexdigest()[:10]}.jpg' if kapak else None
            hazir.append((h, bas, alt, tweet, kapak, ad))
        yayinda = kapak_yayinla({ad: kapak for (_, _, _, _, kapak, ad) in hazir if kapak})
        for h, bas, alt, tweet, kapak, ad in hazir:
            # resim yayındaysa düğme resimli paylaşım sayfasını açar; değilse doğrudan X'i (yalnız metin)
            paylas = PAYLAS_SAYFASI + "#i=" + ad + "&t=" + quote(tweet, safe="") if (yayinda and kapak) else None
            if gonder(bas, alt, link=h["link"], oncelik=4, tweet=tweet, kapak=kapak, paylas=paylas):
                gunluk["sayi"] += 1
            else:   # gönderilemedi (ör. bildirim servisinin sınırı): unutma, sonraki taramada yeniden dene
                gorulen.pop(anahtar(h["link"]), None)
                kok = sorted(kokler(h["baslik"])) if h.get("dil", "tr") == "tr" else None
                basliklar[:] = [b for b in basliklar if b[0] != kok]
                gonderilemeyen += 1
        if fazlasi and gunluk["sayi"] < GUNLUK_SINIR:
            satirlar = [f'{hazirla(h, ozetsiz=True)[0]} ({h["kaynak"]})' for h in fazlasi[:25]]
            ek = f"\n(+{len(fazlasi) - 25} başlık daha)" if len(fazlasi) > 25 else ""
            if gonder(f"{len(fazlasi)} başlık daha", "\n".join(satirlar) + ek, oncelik=3):
                gunluk["sayi"] += 1
        print(f"{calisan}/{len(kaynaklar)} kaynak okundu, {len(yeniler)} yeni eşleşme; "
              f"{gonderilemeyen} tanesi gönderilemedi (sonraki taramada yeniden denenecek).")

    # eski kayıtları temizle
    esik = simdi - HATIRLAMA_GUN * 86400
    durum["gorulen"] = {k: v for k, v in gorulen.items() if v >= esik}
    durum["basliklar"] = [b for b in basliklar if b[1] >= simdi - BENZER_SAAT * 3600]
    durum_yaz(durum)


if __name__ == "__main__":
    main()
