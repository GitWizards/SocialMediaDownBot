# SocialMediaDownBot

<img src="static/img/icon-512.png" alt="Grabbit, la mascotte" height="96">

🐰 **Con Grabbit, il coniglietto che prende al volo i tuoi video.** (bot: @SocialMediaDownBot)

Bot Telegram + sito web per scaricare video e foto da **TikTok, Instagram, X/Twitter, Facebook,
YouTube Shorts, Threads, Pinterest, Tumblr e Bluesky**. Con gestionale web per i dati.

<a href="https://t.me/SocialMediaDownBot"><img src="img/telegram_badge.png" alt="Disponibile su Telegram" height="56"></a>

Versione attuale: vedi [`VERSION`](VERSION) · Novità: [`CHANGELOG.json`](CHANGELOG.json)

## Installazione rapida

```bash
unzip SocialMediaDownBot-vX.Y.Z.zip -d /opt/   # sopra la cartella esistente, poi bash cleanup.sh
cd /opt/SocialMediaDownBot
bash install.sh          # poetry install + .env (dal vecchio config.py) + migrazione DB
nano .env                # imposta almeno ADMIN_PASSWORD (al primo accesso a /admin configuri la 2FA)
```

Pulizia dei file residui (dopo aver caricato la nuova versione sopra la vecchia):

```bash
bash cleanup.sh -n       # mostra cosa eliminerebbe
bash cleanup.sh          # elimina (i vecchi CSV già importati vanno in backups/*.tar.gz)
```

Avvio:

```bash
poetry run python run.py                                 # bot
poetry run gunicorn -c gunicorn.conf.py run_api:app      # sito + gestionale (porta 3636, HTTPS se trova cert/)
```

Con le screen, senza mai creare doppioni:

```bash
bash scripts/screen.sh start      # avvia bot e sito solo se non sono già attivi
bash scripts/screen.sh restart    # riavvia (anche solo uno: restart bot | restart web)
bash scripts/screen.sh status     # cosa è attivo
bash scripts/screen.sh log bot    # entra nella screen (uscita: Ctrl+A poi D)
```

Bot e sito accettano una sola istanza: una seconda copia esce subito.
Servizi systemd pronti in `deploy/` · in alternativa `docker compose up -d`.

> **Aggiornamento dalla v1:** copia `database.db`, `config.py` (o `.env`), `cert/` e `cache/` nella nuova
> cartella, poi `bash install.sh`. La migrazione del DB è automatica e non cancella nulla
> (fai comunque un backup prima).


### Ricontrollo automatico e nuovo tentativo (v2.17)

- Il bot ricontrolla **tutti** i link in errore del database alle **08:00, 16:00 e 00:00** (stesso motore del tasto
  "Ricontrolla errori"). Quelli tornati a funzionare vengono rinviati in chat a chi li aveva chiesti; agli admin arriva
  un riepilogo solo se qualcosa è stato riparato. Un lock impedisce due ricontrolli insieme tra bot e sito.
- Se un download in chat fallisce senza un motivo preciso, il bot lo dice ("ci riprovo tra qualche minuto") e riprova
  da solo **una volta** dopo un'attesa casuale tra 45 secondi e 5 minuti. Se funziona lo manda in chat, altrimenti resta
  al ricontrollo successivo. Non vale per storie, privati, rimossi, profili e inline.

### Registro errori e motivi per l'utente (v2.16)

- I link che non si possono scaricare **per loro natura** hanno un motivo e l'utente riceve la spiegazione giusta
  invece del generico "non trovato": `story` (storie Instagram/Facebook: serve l'accesso), `private`, `unavailable`
  (rimosso), `live`, `nopost` (profilo/pagina). Non finiscono nel registro errori.
- Il **ricontrollo** dei link in errore, i test e la pagina Stato non scrivono più nel registro (prima lo gonfiavano
  a ogni giro). I guasti di rete verso Telegram sono un'unica riga aggiornata ogni 10 minuti.
- **Riserva yt-dlp** per Instagram, Facebook, X e TikTok quando il metodo principale non trova nulla.
- **TikTok a più fonti**: video da ssstik.io → tikdown.com → tikwm.com; foto e album da tikwm.com. Se una fonte è giù o il link è scaduto si passa alla successiva, e il guasto finisce comunque negli **Errori** dell'admin (luogo `tiktok/ssstik`, `tiktok/tikdown`, `tiktok/tikwm`). Video rimossi e post con foto non generano falsi allarmi.
- threadsdown.to non accetta più Instagram: tolto dalla catena (Instaloader → embed → yt-dlp). Per avere anche le
  storie e i contenuti riservati serve una sessione: `INSTAGRAM_USER` + `INSTAGRAM_SESSION_FILE` nel `.env`.
- I link incollati male (due link attaccati, caratteri in coda) vengono ripuliti.

### Amministratori, oblio e foto profilo

- **Admin multipli** (Sistema → Amministratori, solo il proprietario): nome utente + password, 2FA personale al primo
  accesso; con l'ID Telegram non hanno limiti nel bot e ricevono/confermano donazioni e segnalazioni.
- **/deletedata** e "Cancella i dati" nel gestionale: nome, ID, link, lingua, foto e donazioni spariscono; le richieste
  restano come statistiche anonime (`Utente anonimo`, link `🔒 link rimosso`, ID casuale `anon-…`).
- **Foto profilo**: Bot API `getUserProfilePhotos` (utenti) / `getChat` (gruppi). Arrivano quando la persona scarica e,
  per tutti gli altri, da un recupero in sottofondo ogni 10 minuti (30 chat per volta, 1 al secondo). Chi nasconde
  la foto ai bot nelle impostazioni privacy di Telegram resta con le iniziali: non esiste un modo per aggirarlo.

### Diagnostica di un link sul server

```bash
poetry run python scripts/prova_link.py <link>
```
Mostra versione, servizi raggiungibili dal server (con l'avviso se c'è la protezione Cloudflare), esito del downloader
e file prodotto. Non scrive nel registro e non manda nulla su Telegram: copia l'output e mandalo a Claude.

### Verifica dei file sul server

```bash
bash scripts/verifica.sh
```
Confronta i file con `MANIFEST.sha256` (incluso in ogni zip) e stampa cosa **manca**, cosa è **diverso** e cosa è
**in più** (residui → `bash cleanup.sh`). Crea `verifica-<data>.zip` con sole impronte sha256 e info tecniche
(versione, Python, ffmpeg, schema DB, screen attive): niente `.env`, database, certificati o dati utenti.
Mandalo a Claude per un confronto preciso con l'ultima versione.

### Identità e mascotte Grabbit

- Il nome resta **Social Media Downloader / @SocialMediaDownBot**; **Grabbit** è la mascotte (coniglietto con il naso a freccia).
- Palette: carota `#FF9A3C` · corallo `#FF5A4E` · frutti di bosco `#E8306A` · crema `#FFF8F0` · inchiostro `#2A1636`.
- Icone in `static/img/` (svg, png 192/512, maskable, favicon, apple-touch, `telegram-avatar.jpg`, `og-image.jpg`)
  e animazione di attesa `processing.mp4`/`.gif`.
- All'avvio il bot aggiorna da solo le descrizioni (9 lingue); il nome non viene toccato.
  **La foto del bot va cambiata a mano**: BotFather → `/setuserpic` → `static/img/telegram-avatar.jpg`.

### Link risolti → rinvio in chat

Quando un link in errore torna a funzionare (Ricontrolla errori, oppure "Riprova il download" su una richiesta),
chi l'aveva chiesto lo riceve in chat con "✅ Il link che prima non funzionava ora va!". Una volta per chat,
non conta nel limite gratuito, le richieste dal sito vengono saltate. Il bot svuota la coda ogni 15 secondi.

### Limite gratuito e donazioni (gestionale → Donazioni)

- Default **30 download riusciti al mese solare** per utente (l'admin no). Scelto sui dati reali: l'85% degli
  utenti-mese sta sotto, chi supera di solito ne fa centinaia.
- Oltre il limite: messaggio con anteprima della pagina `/dona` (immagine con l'importo, es. "0,50 € = download illimitati
  per 30 giorni"), pulsante "💛 Dona" (paypal.me/fast0n/<importo>EUR) e codice `SMD-…` da scrivere nella nota, poi "✅ Ho donato".
  L'importo accetta decimali (anche 0,50 €). **L'anteprima su Telegram funziona solo con un certificato HTTPS valido.**
- Ti arriva su Telegram la richiesta con **✅ Sblocca / ❌ Non trovata**; l'utente viene avvisato nella sua lingua.
  Sblocco = download illimitati per 30 giorni (si sommano). Tutto configurabile; c'è anche lo sblocco manuale.
- `/usage` mostra all'utente quanti download gli restano; avviso automatico quando ne restano 5 e 1.
- Il sito resta libero.

### News (gestionale → News)

- **Annuncio aggiornamento** (manuale): "🚀 Il bot si è aggiornato alla versione X", tradotto nella lingua di ogni
  utente, con pulsante facoltativo "🌐 Apri il sito". Prova a te, invio in background con avanzamento e stop,
  chi ha bloccato il bot viene segnato. Avvisa se la versione è già stata annunciata.
- **Pubblicità settimanale**: attiva/disattiva, giorno della settimana (ore 08:00), a tutti o 1/4 a rotazione.
- Storico degli ultimi invii.

### Foto profilo (base64 nel database)

- Metodo veloce: pagina pubblica `t.me/<username>` (og:image), poi Bot API come riserva; per i gruppi la foto del gruppo.
- Salvate nella tabella `avatars` come data URI JPEG 96 px (~3 KB): niente più file in `cache/`.
  Le vecchie `cache/*.jpg` vengono importate e cancellate al primo avvio del bot.
- Senza foto: immagine di default con le iniziali (SVG generato al volo).
- Gestionale → **Utenti → Rigenera foto** (thread separato, con avanzamento e stop) o "Aggiorna foto profilo"
  dal dettaglio utente. Se il download fallisce resta la foto precedente.

### Modalità inline: `@SocialMediaDownBot link` in qualsiasi chat

1. BotFather → `/setinline` (attiva) e `/setinlinefeedback` → **100%** (serve per l'avvio automatico).
2. In una chat qualsiasi scrivi `@SocialMediaDownBot <link>` e tocca l'animazione "Cerco il contenuto".
3. Il messaggio si aggiorna (ricerca, download %, invio) e diventa il video/foto.
   Senza inline feedback basta toccare **▶️ Avvia download**.

I file da caricare passano da `STORAGE_CHAT_ID` (default `ADMIN_ID`): vengono cancellati subito, resta il file_id.
Gli album inline mostrano il primo elemento + pulsante "📚 Vedi tutti" verso il sito.

### Instagram e Pinterest (nessuna API richiesta)

- **Instagram**: Instaloader in modalità anonima (post, reel, caroselli pubblici). Se Instagram blocca l'IP
  (401/403/429) va in pausa per `INSTAGRAM_COOLDOWN` secondi e si usa subito threadsdown.to: l'utente non aspetta.
  Facoltativo: `INSTAGRAM_USER` + `INSTAGRAM_SESSION_FILE` (sessione creata con `instaloader --login=UTENTE`).
- **Pinterest**: lettura diretta della pagina del pin (video .mp4 alla qualità più alta, immagini in `originals`,
  og:image, JSON-LD, oEmbed); pinterestdownloader.io resta come riserva.

## Struttura

| Percorso | Contenuto |
|---|---|
| `run.py` | Bot Telegram (python-telegram-bot 21+/22, asincrono) |
| `run_api.py` | Sito, API, proxy media e gestionale `/admin` (Flask) |
| `core/` | config, database, traduzioni, piattaforme, caption, sessione HTTP |
| `downloaders/` | un modulo per ogni social |
| `locales/*.json` | traduzioni bot + sito (aggiungi un file per una nuova lingua) |
| `templates/`, `static/` | pagine, CSS, JS, icone |
| `scripts/bump_version.py` | nuova versione + changelog + tag git |

## Comandi del bot

`/start` · `/language` · `/help` · `/privacy` · `/deletedata` · `/version` — admin: `/send_message`

**Icona del bot:** `static/img/telegram-avatar.png` (640×640) → su @BotFather: `/setuserpic`.

## Pagine web

| URL | |
|---|---|
| `/` | ricerca · `/d?url=…` risultato |
| `/status` | stato dei downloader (cache 5 min) |
| `/privacy` · `/terms` | informativa privacy e termini (IT/EN) |
| `/admin` | dashboard · `/admin/requests` · `/admin/users` · `/admin/export.csv` |
| `/api/v2/download?url=…` | API JSON · `/?api=…` API v1 · `/api` stato · `/api/version` · `/api/changelog` |

## Dipendenze (Poetry)

Le dipendenze sono in `pyproject.toml` e bloccate in `poetry.lock` (compatibile con Poetry 1.5+).

```bash
poetry install --no-root          # installa (con i test: poetry install --no-root --with dev)
poetry add nome-pacchetto         # aggiunge una dipendenza
poetry update yt-dlp              # aggiorna yt-dlp (da fare spesso: i social cambiano di continuo)
poetry run pytest -q              # test rapidi
```

## Versionamento

[Semantic Versioning](https://semver.org): `MAJOR.MINOR.PATCH`, ogni release ha un tag git `vX.Y.Z`,
una voce in `CHANGELOG.json` e lo stesso numero in `VERSION` e `pyproject.toml`.

```bash
poetry run python scripts/bump_version.py patch "Fix Instagram" --fixed "Caroselli Instagram" --tag
git push --follow-tags
```

## Note

Realizzato in Python con [python-telegram-bot](https://github.com/python-telegram-bot/python-telegram-bot).
Un grazie ad [Akasakaid](https://github.com/akasakaid) per aver avviato il progetto.

[![Dona](https://img.shields.io/badge/Dona-PayPal-blue.svg)](https://paypal.me/fast0n)
