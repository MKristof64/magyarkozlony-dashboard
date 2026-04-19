# Magyar Közlöny AI Figyelő

Ez a program a [Magyar Közlöny](https://www.magyarkozlony.hu/) hivatalos RSS feedjét figyeli, letölti a frissen megjelent PDF-eket, kinyeri belőlük a jogszabályszöveget, majd:

- rövid összefoglalót készít,
- közérthetőbbre egyszerűsíti a lényeget,
- kiemeli a fő változásokat,
- megpróbálja felismerni a hatálybalépést,
- és jelzi, ha az automatikus ellenőrzések szerint bizonytalan az eredmény.

OpenAI API-kulccsal mélyebb, természetes nyelvű értelmezést is tud készíteni, de nélküle is működik szabályalapú módban.

## Mit tud

- RSS-alapú friss közlönyfigyelés
- PDF-letöltés és helyi gyorsítótárazás
- tartalomjegyzékből jogszabályok szétbontása
- Markdown és JSON jelentés mentése
- folyamatos figyelő mód

## Telepítés

PowerShellből:

```powershell
cd C:\Users\krist\Documents\Codex\2026-04-19-fejlessz-nekem-egy-mesters-ges-intelligenci
py -m pip install -r requirements.txt
```

## Fő használat: böngészős dashboard

A fő nézet most egy helyi, böngészőben megnyíló dashboard:

```powershell
py .\magyarkozlony_ai.py dashboard --open-browser
```

Mit tud ez a nézet:

- külön dátumablakban mutatja az elmúlt 10 napot,
- külön ablakban mutatja a mai napot,
- külön ablakban mutatja a holnapi helyet is,
- minden megnyitáskor újra lekérdezi a Magyar Közlöny feedjét,
- ezért ha holnap nyitod meg, a holnap megjelenő közlöny is ugyanígy elemződik és összefoglalódik.

A szerver alapértelmezésben itt fut:

```text
http://127.0.0.1:8788/
```

## Egyedi parancsok

Legfrissebb közlöny feldolgozása konzolos módban:

```powershell
py .\magyarkozlony_ai.py scan --limit 1
```

Több friss közlöny feldolgozása:

```powershell
py .\magyarkozlony_ai.py scan --limit 3
```

Folyamatos figyelés 15 percenként:

```powershell
py .\magyarkozlony_ai.py watch --interval 900
```

Csak az új, még nem látott közlönyök feldolgozása:

```powershell
py .\magyarkozlony_ai.py scan --limit 5 --only-new
```

## OpenAI bekapcsolása

Ha van OpenAI API-kulcsod, PowerShellben így állíthatod be a futó terminálra:

```powershell
$env:OPENAI_API_KEY="sk-..."
```

Opcionálisan modell is megadható:

```powershell
$env:OPENAI_MODEL="gpt-5"
```

Ezután ugyanaz a `scan` vagy `watch` parancs mélyebb nyelvi elemzést is használ.

Ha kifejezetten nem akarod használni az OpenAI-réteget:

```powershell
py .\magyarkozlony_ai.py scan --limit 1 --no-ai
```

## Kimenetek

A program ezeket hozza létre:

- `output\YYYY-SZAM.md` - emberileg olvasható jelentés
- `output\YYYY-SZAM.json` - géppel feldolgozható struktúrált kimenet
- `data\pdf\YYYY-SZAM.pdf` - letöltött PDF gyorsítótár
- `data\state.json` - már feldolgozott RSS elemek állapota

## Gyors indítás

Windows alatt a `futtatas.bat` fájlt is használhatod:

```powershell
.\futtatas.bat
```

Az Asztalon a `MagyarKozlonyAI.bat` ugyanezt a dashboardot indítja el és automatikusan megnyitja a böngészőt.

## Állandó online hosztolás

A projekt most már valódi webappként is futtatható, tehát nem kell hozzá, hogy a saját géped be legyen kapcsolva.

Ehhez elkészültek ezek a fájlok:

- `webapp.py` - Flask alapú webes belépési pont
- `Procfile` - platform start parancs
- `Dockerfile` - konténeres futtatás
- `render.yaml` - Render deploy leírás
- `runtime.txt` - Python verzió

### Helyi webapp teszt

```powershell
cd C:\Users\krist\Documents\Codex\2026-04-19-fejlessz-nekem-egy-mesters-ges-intelligenci
py -m pip install -r requirements.txt
py .\webapp.py
```

### Renderre feltöltés

Ez a legegyszerűbb mindig online megoldás:

1. Töltsd fel ezt a projektmappát egy Git alapú tárhelyre.
2. Renderen hozz létre egy új `Web Service`-t.
3. A belépési pont: `webapp:app`
4. A start parancs:

```text
gunicorn -w 1 -k gthread -b 0.0.0.0:$PORT webapp:app
```

5. Ha van OpenAI API-kulcsod, állítsd be az `OPENAI_API_KEY` környezeti változót is.

### Környezeti változók

- `DAYS_BACK=10`
- `DAYS_FORWARD=1`
- `FEED_LIMIT=40`
- `MAX_ACTS=5`
- `CACHE_SECONDS=600`
- `AUTO_REFRESH_SECONDS=300`
- `OPENAI_API_KEY=...` opcionális
- `OPENAI_MODEL=gpt-5` opcionális

## GitHub Pages: mindig elérhető publikus verzió

Van hozzá GitHub Pages-es, géptől független kihelyezés is:

- `build_static_site.py` - statikus HTML + JSON generálás
- `.github/workflows/deploy-pages.yml` - automatikus GitHub Actions deploy

Ez a megoldás úgy működik, hogy a GitHub Actions 30 percenként újragenerálja az oldalt, és GitHub Pages-re publikálja. Így a megosztott link akkor is betölt, ha a saját géped ki van kapcsolva.

## Fontos megjegyzés

Ez egy automatikus kivonatoló és egyszerűsítő program. Jogi döntés előtt mindig ellenőrizd a teljes hivatalos szöveget is a Magyar Közlönyben.
