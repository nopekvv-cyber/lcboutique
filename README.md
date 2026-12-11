# LC boutique — asistent automat Telegram

Botul urmărește grupul privat în care postați produsele de la producători. Pentru fiecare produs:

1. identifică produsul (rochie, costum, bluză, geacă etc.), din poze și text;
2. preia exact codul, mărimile, materialul, compoziția, culorile, detaliile și măsurătorile;
3. traduce descrierea din ucraineană/rusă în română, scurt și frumos;
4. scoate datele producătorului (telefoane, conturi, adrese, manageri, depozit, prețuri);
5. calculează prețul: `(grivne × 0,50 sau dolari × 20) + 100 lei + profit`, rotunjit la un preț comercial (550, 590, 650, 680, 690…);
6. publică pe canalul LC boutique pozele originale + textul, cu secțiunea de comandă la final.

Nu cere confirmare. În grupul sursă primiți doar un reply scurt:
`✅ Publicat: Rochie midi — cod R-1452 — 650 lei` plus calculul, ca să îl puteți verifica (clientele nu îl văd).
Dacă lipsește codul sau prețul, produsul **nu** se publică și primiți un avertisment `⚠️`.

## Exemplu de postare

```
Costum din tricot

Cod/Model: 1390
Mărimi: 42-44, 46-48
Material: tricot turcesc
Culori: marsala, negru, roșu, roz
💰 Preț: 980 lei

📩 Comandă aici ➡️ instagram.com/_lcboutique
```

## Publicare programată

Puteți trimite oricâte produse odată în grupul privat. Botul le procesează imediat și le pune în **coadă**
(🕒 Programate în mini-aplicație), apoi le publică:
- **Imediat** (implicit): la un minut după ce ați terminat de trimis, grupate pe topicuri;
- **Programat**: la orele alese, fiecare cu numărul ei de produse (ex. 10:00 → 3, 13:00 → 10, 18:00 → 5),
  ora Chișinăului. Ce nu încape într-o zi se publică a doua zi.

În 🕒 Programate vedeți ordinea și ora la care se publică fiecare produs, le puteți muta mai devreme / mai târziu,
edita (preț, culori, reducere…) înainte de publicare, publica imediat sau scoate din coadă. Coada se păstrează și
după o repornire a botului.

**Același cod nu se publică de două ori în aceeași zi** (ora Moldovei): botul vă anunță în grupul privat. În zilele următoare, același cod se publică normal.

## Reducere și stoc epuizat

În editorul fiecărui produs (publicat sau programat):
- **Preț vechi** (sau butonul −10%): postarea arată `Preț: ~~790 lei~~ 690 lei 🔥 −13%`;
- **Stoc epuizat**: deasupra postării apare „❌ STOC EPUIZAT”, ca clientele să nu mai întrebe.

## Mini-aplicația de editare

În chatul privat cu botul: butonul **🛍 Deschide aplicația** de lângă câmpul de scris, mesajul fixat sus cu același
buton (botul îl trimite singur administratoarelor grupului privat) sau orice mesaj scris botului, la care răspunde
cu butonul. Din aplicație puteți:

- vedea toate produsele ca într-un catalog (poză, preț, cod), căuta după cod/nume și filtra pe topic;
- schimba prețul (cu butoanele −50 / +50 sau scris), denumirea, codul, mărimile, culorile, materialul,
  compoziția și măsurătorile — cu previzualizare „așa o văd clientele” înainte de salvare;
- scoate poze din postare, muta produsul în alt topic, „ridica sus” produsul (îl republică) sau îl puteți șterge;
- la **Setări**: cursul grivnei și al dolarului și costul transportului, cu un exemplu de calcul.

Acces au doar membrele grupului privat sursă, administratoarele grupului de vânzare și `ALLOWED_USER_IDS`.

Configurare în Railway (o singură dată):
1. **Settings → Networking → Generate Domain** (portul îl setează Railway singur). Botul preia adresa automat.
2. **Volume:** click dreapta pe serviciu → **Attach Volume**, cu mount path `/app/data`. Aici se păstrează
   postările și setările; fără volum se pierd la fiecare redeploy.

**Postările vechi ale botului** (publicate înainte de mini-aplicație):
- una câte una: în grupul de vânzare, Reply la textul cu prețul și scrieți `/edit` — apare în aplicație;
- toate odată: în chatul privat cu botul scrieți `/importa`. Botul parcurge grupul în fundal (poate dura
  câteva ore; mesajele care clipesc în chat se șterg singure) și raportează câte a găsit. `/stop` îl oprește.

La postările vechi se pot schimba textul și prețul; mutarea în alt topic și ștergerea se fac din Telegram,
pentru că botul nu le știe toate pozele. Postările puse manual (nu de bot) nu pot fi editate de bot.

Prețul se poate schimba și rapid, cu `/pret 750` ca răspuns la confirmarea ✅ (grupul privat) sau la postare
(grupul de vânzare, doar administratoare).

## Cum postați în grupul sursă

- **Poze + text = un produs.** Trimiteți/redirecționați oricâte albume de poze, apoi textul — pe ultimele poze
  sau ca mesaj separat. Tot ce a venit înainte de text devine un singur produs. Botul așteaptă textul până la
  3 minute de la ultima poză (`PHOTOS_WAIT_SECONDS`).
- Dacă textul vine primul, pozele trimise imediat după el (în max. 25 s) se atașează lui.
- Pe canal se publică întâi toate pozele (albume de maxim 10, limita Telegram, împărțite egal), iar descrierea
  apare la final, sub ultimul album.
  Pentru analiză asistentul vede primele 20 de poze, la rezoluție redusă (mai ieftin).
- Mai multe produse (coduri diferite) în aceeași postare: botul face câte o postare separată pentru fiecare și
  împarte pozele între ele. Cel mai sigur este totuși câte un album per produs.
- Produsele postate unul după altul se adună timp de 60 s de liniște, apoi se publică **grupate pe categorii**
  (rochii cu rochii, costume cu costume, …).

## Topicurile din grupul de vânzare

Fiecare produs se publică în topicul lui (Rochițe, Costume, Scurte / trenciuri, Maiouri etc.).
Telegram nu lasă botul să citească lista de topicuri, așa că îl învățați o singură dată:

1. Botul trebuie să fie administrator în grupul de vânzare (cu dreptul de a posta).
2. Intrați în fiecare topic și scrieți `/id`. Botul răspunde „✅ Aici se publică: …”.
3. Dacă răspunde ⚠️ sau arată o categorie greșită (se întâmplă când topicul a fost redenumit),
   scrieți în acel topic: `/topic Maiouri` (sau `/topic Scurte / trenciuri` etc.).
4. `/topics` arată ce topicuri sunt învățate (✅) și ce lipsește (❌).

Botul salvează topicurile în Telegram (în descrierea botului), deci nu se pierd la redeploy.
Produsele dintr-o categorie fără topic învățat se publică în General, iar confirmarea vă spune asta.
„Haine pe loc în Chișinău” nu se alege automat. „Mărimi mari” și „Haine pentru bărbați” se aleg doar
când producătorul le prezintă explicit așa.

## Calculul prețului

| Categorie | Profit |
|---|---|
| malete, topuri, body-uri, bluze | 100–150 lei |
| rochii, cămăși, pantaloni, blugi, fuste, compleuri | 150–200 lei |
| costume, costume sport, sacouri, cardigane | 150–200 lei |
| veste, geci/scurte, paltoane | 200–300 lei |

Profitul exact din interval îl alege automat asistentul după preț, material și complexitatea modelului;
apoi prețul se rotunjește la cel mai apropiat preț cu terminația 50, 80 sau 90, fără a ieși din interval.

Se folosește întotdeauna **prețul drop**; dacă producătorul nu dă preț drop, se ia prețul opt, apoi prețul simplu,
apoi retail. Prețurile în dolari se calculează cu **1 $ = 20 lei** (`USD_TO_LEI`), apoi aceeași formulă:
`(dolari × 20) + 100 lei + profit`. Dacă lipsește un material, culoare etc., rândul respectiv pur și simplu nu apare.

## Instalare

1. **Botul**: la [@BotFather](https://t.me/BotFather) → `/newbot` → copiați tokenul.
   Apoi `/setprivacy` → alegeți botul → **Disable** (ca să vadă toate mesajele din grup).
2. Adăugați botul în **grupul sursă** și în **canalul LC boutique** ca administrator
   (în canal cu dreptul „Post messages").
3. **ID-urile**: porniți botul întâi doar cu `TELEGRAM_BOT_TOKEN` și `ANTHROPIC_API_KEY`. Scrieți `/id` în grupul
   sursă și în canal — botul răspunde cu ID-ul (ex. `-1001234567890`). Pentru un canal public puteți pune
   și direct `@numele_canalului` la `TARGET_CHAT_ID`.
4. **Cheia Claude**: [console.anthropic.com](https://console.anthropic.com) → API Keys.
5. Copiați `.env.example` în `.env` și completați valorile.
6. Porniți botul pe un server care rulează permanent (VPS, Railway, Render, Fly.io etc.):

```bash
# cu Docker
docker build -t lcboutique .
docker run -d --restart unless-stopped --env-file .env --name lcboutique lcboutique

# sau direct cu Python 3.11+
pip install -r requirements.txt
set -a; . ./.env; set +a
python -m lcboutique
```

## Teste

```bash
pip install -r requirements-dev.txt
python -m pytest
```

## Limitări

- Publicarea este pe canalul Telegram. Textul este scris să fie potrivit și pentru Instagram, dar postarea
  automată pe Instagram nu este inclusă (cere cont Business și aprobare Meta).
- Sunt preluate pozele și videoclipurile trimise ca media obișnuită; imaginile trimise ca „fișier" sunt ignorate.
- Produsele în așteptare (cele 60 s de grupare) se pierd dacă botul este repornit exact atunci.
