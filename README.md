# grommunio-mcp

Ponte **MCP** (Model Context Protocol, il protocollo con cui gli assistenti AI usano strumenti esterni) verso una casella **grommunio**, tramite **EWS** (Exchange Web Services, la stessa interfaccia di Exchange). Dà a un assistente (Claude, Grok…) accesso a posta, calendario, attività e contatti, con un **livello di accesso diverso per ogni client**.

```
Claude (IP Anthropic) ─┐
                       ├─443─► router ─► nginx sulla VM grommunio (mcp.example.com)
Grok   (IP Google)  ───┘                      │  filtro: X-MCP-Access + IP
                                              ▼
                               container sul TrueNAS 192.168.1.10:8090
                                              │  segreto nell'URL -> casella + livello
                                              ▼  EWS
                               grommunio  https://mail.example.com/EWS/Exchange.asmx
```

| File | Dove va | A cosa serve |
|---|---|---|
| `server.py`, `Dockerfile`, `requirements.txt` | TrueNAS | codice e costruzione dell'immagine |
| `docker-compose.yml` | TrueNAS (YAML dell'app) | come avviare il container |
| `.env.example` | TrueNAS, da copiare in `.env` | configurazione (password e segreti solo nel `.env`) |
| `nginx/mcp.conf` | **VM grommunio**, in `/etc/nginx/conf.d/` | pubblicazione su internet con il filtro |

Nomi, indirizzi e IP nei file sono **esempi** da adattare:

| Esempio | Cosa rappresenta |
|---|---|
| `mail.example.com` | nome pubblico di grommunio |
| `mcp.example.com` | nome pubblico del connettore |
| `mcp-service@example.com` | account di servizio grommunio usato dal connettore |
| `mario.rossi@example.com` | casella a cui accede il connettore |
| `192.168.1.10` | IP del TrueNAS che ospita il container |
| `192.168.1.0/24` | rete LAN di casa |
| `/mnt/tank/apps/grommunio-mcp` | cartella sul TrueNAS (`tank` = nome del pool) |

---

## Strumenti

| Area | Strumenti |
|---|---|
| Generale | `whoami` (casella, account di servizio e livello del client), `upload_link` (link monouso per caricare un file da allegare) |
| Posta, lettura | `list_folders`, `search_emails`, `read_email`, `get_attachment` |
| Posta, scrittura | `send_email`, `create_draft`, `send_draft`, `reply_email`, `forward_email`, `mark_email`, `move_email`, `delete_email` |
| Calendario | `list_events`, `read_event`, `create_event`, `update_event`, `delete_event` |
| Attività | `list_tasks`, `read_task`, `create_task`, `update_task`, `complete_task`, `delete_task` |
| Contatti | `search_contacts` (contatti personali e rubrica del server), `read_contact`, `create_contact`, `update_contact`, `delete_contact` |

- `create_event` accetta invitati obbligatori (`attendees`) e facoltativi (`optional_attendees`).
- `update_event` può aggiungere invitati (`add_attendees`, `add_optional_attendees`) o toglierli (`remove_attendees`). Se cambiano solo gli invitati, l'invito parte solo a chi è stato aggiunto o tolto.
- `read_task` legge un'attività con le note in testo leggibile.
- `update_task` cambia solo i campi indicati: titolo, scadenza (`""` la toglie), importanza (Low/Normal/High). Le note si cambiano con `note_edits`, una lista di `{find, replace}`: cambia solo il pezzo trovato, `replace` vuoto cancella, `<s>testo</s>` barra, `find` vuoto aggiunge in fondo. `find` deve comparire una sola volta, altrimenti lo strumento non modifica nulla. Può attraversare grassetti e collegamenti. `body` sostituisce tutte le note. 
- **Note delle attività, formati.** Le note possono esistere in due rappresentazioni: testo semplice (`PR_BODY`, quella che leggono i telefoni con la sincronizzazione mobile) e HTML (`PR_HTML`). Il connettore le legge e le scrive direttamente tutte e due, perché via EWS il campo `body` ne mostra una sola e scriverla lascia l'altra com'era (il telefono vedrebbe note vecchie). Regole:
  - il **testo semplice c'è sempre**, anche quando l'attività è nata con HTML o ha solo HTML;
  - l'**HTML non viene introdotto** se non serve: un testo senza markup (anche in `create_task`) resta solo testo semplice;
  - se il testo contiene markup che nel testo semplice si perderebbe (`<b>`, `<a href>`, tabelle, elenchi, titoli...) si salvano **tutte e due**: l'HTML e la sua versione leggibile (collegamenti come `testo (indirizzo)`, celle separate da tabulazione, elenchi con `- `);
  - se l'attività ha già tutte e due, le modifiche con `note_edits` vanno a tutte e due; gli a capo del testo semplice (`\r\n` o `\n`) restano quelli originali;
  - nel testo semplice `<s>testo</s>` diventa testo barrato con il carattere Unicode di barratura;
  - se il server rifiutasse la scrittura delle proprietà MAPI, il connettore ripiega sul campo EWS `body` in solo testo semplice e lo segnala nel campo `avviso` della risposta.
- `create_task` accetta `body` con o senza HTML e applica le stesse regole.
- `send_draft` invia una bozza già in Bozze così com'è (destinatari, testo, allegati): la bozza esce da Bozze e la copia va in Posta inviata. Rifiuta messaggi che non sono bozze o senza destinatari. Una bozza vecchia che non serve più si toglie con `delete_email`.
- `search_contacts` cerca nei contatti personali per nome, cognome, "Salva come", email, azienda o numero di telefono (parole in qualunque ordine; per il telefono bastano 4 cifre, spazi e prefissi non contano) e nella rubrica del server; con `query` vuota elenca i contatti personali. Solo i contatti personali hanno un `ref`, quelli della rubrica del server non si modificano.
- `create_contact` crea un contatto nella cartella Contatti: nome, cognome, azienda, ruolo, reparto, fino a 3 email, telefoni `[{type, number}]` (`mobile`, `work`, `home`, `work_fax`, `other`, `company`…, anche in italiano: `cellulare`, `ufficio`, `casa`, `fax`, `altro`, `centralino`), indirizzi `[{type: work|home|other, street, city, state, zipcode, country}]`, compleanno, sito, soprannome, note (testo semplice). Il nome visualizzato e il "Salva come" (`Cognome, Nome`) si compongono da soli se non indicati. Se esiste già un contatto con lo stesso nome o la stessa email lo crea lo stesso e lo segnala in `avviso`.
- `update_contact` cambia solo i campi indicati (`""` svuota). Email: `emails` sostituisce tutto, `add_emails`/`remove_emails` aggiungono o tolgono. Telefoni: cambia solo i tipi indicati, `number: ""` toglie quel numero. Indirizzi: sostituisce quello del tipo indicato, un indirizzo con solo `type` lo toglie. Se cambiano nome o cognome si aggiornano anche nome visualizzato e "Salva come", a meno che fossero stati personalizzati.
- `delete_email`, `delete_event`, `delete_task` e `delete_contact` spostano in Posta eliminata, quindi è tutto recuperabile.
- Ogni risultato ha un `ref` di 8 caratteri da usare al posto dell'id EWS lungo.
- `send_email`, `create_draft`, `reply_email` e `forward_email` accettano allegati in due modi: `attachments` (file nuovi, `{name, content_base64, content_type?}`) e `attach_from` (allegati di un messaggio già in casella, `{message_id, attachment_name}`, senza ripassare il contenuto). Limite complessivo per messaggio: `MAX_ATTACH_MB`, predefinito 20 MB. Gli allegati di tipo messaggio (mail allegate a mail) si rimandano con `forward_email`.
- `attach_upload`: lista di codici `upload_id` di file caricati prima con `POST /<segreto>/upload` (vedi sotto). È il modo per allegare file che l'assistente ha sul suo computer di lavoro senza ricopiarli in base64 dentro la chiamata MCP.
- `attach_url`: lista di indirizzi `http`/`https`. È il container a scaricare i file da Internet e ad allegarli, così l'assistente può mandare per email un file trovato sul web senza passarne il contenuto. Vale lo stesso limite `MAX_ATTACH_MB`. Si disattiva con `ATTACH_URL_ENABLED=false`.

## Caricamento di file (`upload_link` e `/upload`)

Un assistente che ha un file sul suo computer di lavoro (per esempio un allegato ricevuto in chat) lo carica con una normale richiesta HTTP e poi negli strumenti passa solo il codice. Così i byte non passano dentro la chiamata MCP, dove andrebbero ricopiati in base64 (lento e soggetto a errori).

**Modo normale, senza segreto: lo strumento `upload_link`.** L'assistente chiama `upload_link(name="documento.pdf")` e riceve un link `https://mcp.example.com/u/<token>`:
- vale **una sola volta** e per `UPLOAD_LINK_MIN` minuti (predefinito 10);
- è legato alla casella e al livello del client che l'ha chiesto;
- il segreto del connettore non compare mai, quindi l'assistente non deve conoscerlo;
- richiede `PUBLIC_URL` nel `.env` (es. `https://mcp.example.com`).

```bash
curl -sS --data-binary @documento.pdf "https://mcp.example.com/u/<token>"
```

La risposta è la stessa descritta sotto. Dal filtro di nginx passa come qualsiasi richiesta senza intestazione: quindi solo dagli IP consentiti.

**Modo con il segreto** (per script propri):

```bash
curl -sS --data-binary @documento.pdf "https://mcp.example.com/<segreto>/upload?name=documento.pdf"
```

| Elemento | Significato |
|---|---|
| `<segreto>` | lo stesso segreto dell'URL del connettore: decide casella e livello |
| `?name=` | nome con cui il file comparirà come allegato |
| corpo | i byte del file così come sono (`--data-binary`), non multipart |
| `Content-Type` | facoltativo: se manca o è generico si ricava dall'estensione |

Risposta:

```json
{"upload_id": "up_…", "name": "documento.pdf", "size": 96922, "content_type": "application/pdf",
 "sha256": "…", "expires_in": 3600}
```

`sha256` è l'impronta del file ricevuto: confrontandola con quella del file originale si verifica che sia arrivato intatto. Poi, per esempio, `send_email(..., attach_upload=["up_…"])`.

Regole:
- stessi controlli del resto del connettore: segreto nell'URL, intestazione `X-MCP-Access` che deve coincidere con il livello, filtro IP di nginx (nessuna modifica a `mcp.conf`);
- vietato ai client `read`;
- un codice vale solo per la casella del segreto con cui è stato caricato;
- i file restano **in memoria** (il container è `read_only`) per `UPLOAD_TTL_MIN` minuti (predefinito 60), poi spariscono; un riavvio del container li cancella;
- massimo `MAX_ATTACH_MB` per file e `UPLOAD_TOTAL_MB` (predefinito 60 MB) in tutto;
- il nome del file finisce nel log del container, il contenuto no;
- si disattiva con `UPLOAD_ENABLED=false`.

## Sicurezza: livelli per client

Ogni client ha nel `.env` tre righe con lo stesso suffisso libero `<x>`:

```
CLIENT_SECRET_<x>=...        # segreto nell'URL (almeno 24 caratteri)
CLIENT_MAILBOX_<x>=...       # casella che può usare
CLIENT_ACCESS_<x>=full       # full | write | read
```

| Livello | Cosa può fare | Da dove (nginx) | Intestazione `X-MCP-Access` |
|---|---|---|---|
| `full` | tutto | solo IP Anthropic e LAN | assente oppure `full` |
| `write` | tutto tranne `move_email`, `delete_email`, `delete_event`, `delete_task`, `delete_contact` | ovunque | `write` |
| `read` | solo strumenti di lettura | ovunque | `read` |

Il controllo avviene in due punti:

1. **nginx** fa passare da qualsiasi IP solo chi dichiara `write` o `read`. Chi dichiara `full`, o non dichiara niente, deve arrivare dagli IP consentiti.
2. **il server** confronta il livello dichiarato con quello del segreto usato: se non coincidono risponde `403`. Chi ha un segreto `full` non può quindi dichiarare `write` per aggirare il filtro IP.

Altre protezioni:
- il segreto non finisce nei log, né di nginx (`access_log off`) né del container (`access_log=False`);
- un client `write` vede comunque gli strumenti di cancellazione nell'elenco, ma se li usa riceve un rifiuto, e nel log compare `client <x> (write): delete_email rifiutato`.

L'indirizzo del connettore può essere sia `https://mcp.example.com/<segreto>` sia `https://mcp.example.com/<segreto>/mcp`. Con lo stesso segreto, `https://mcp.example.com/<segreto>/upload` serve per caricare file.

---

## Installazione da zero

### 1. Prerequisiti

- TrueNAS SCALE 24.10 o successivo (app basate su Docker).
- Un account di servizio in grommunio (qui `mcp-service@example.com`) con i permessi delegati sulla casella da usare.
- Un record DNS `mcp.example.com` verso l'IP pubblico di casa (va bene un CNAME verso `mail.example.com`).
- Il certificato TLS che copra `mcp.example.com` sulla VM grommunio.

### 2. Portare i file sul TrueNAS

Dalla shell del TrueNAS:

```bash
sudo git clone --depth 1 https://github.com/marcolega/grommunio-mcp.git /mnt/tank/apps/grommunio-mcp
```

Aggiornamenti successivi (il `.env` non viene toccato, è in `.gitignore`):

```bash
cd /mnt/tank/apps/grommunio-mcp && git fetch -q --depth 1 origin main && git checkout -q -f -B main origin/main && git log --oneline -1
```

Se la shell si rifiuta per "dubious ownership" (cartella di un altro utente):
`git config --global --add safe.directory /mnt/tank/apps/grommunio-mcp`.

### 3. Configurazione e costruzione (shell del TrueNAS)

Il blocco crea il `.env` con due segreti nuovi e costruisce l'immagine:

```bash
cd /mnt/tank/apps/grommunio-mcp && \
sudo cp .env.example .env && sudo chmod 600 .env && \
sudo sed -i "s/^CLIENT_SECRET_1=.*/CLIENT_SECRET_1=$(openssl rand -hex 24)/; s/^CLIENT_SECRET_2=.*/CLIENT_SECRET_2=$(openssl rand -hex 24)/" .env && \
sudo docker build -t grommunio-mcp:1.16 . && \
echo "Ora metti la password: sudo nano /mnt/tank/apps/grommunio-mcp/.env"
```

Metti la password dell'account di servizio in `EWS_PASSWORD`, controlla caselle e livelli dei client, salva. Poi prova il collegamento a grommunio:

```bash
cd /mnt/tank/apps/grommunio-mcp && \
sudo docker run --rm --env-file .env --entrypoint python grommunio-mcp:1.16 -c "
import server
server.CURRENT.set(next(iter(server.MAILBOXES.values())))
a = server.account()
print('OK, posta in arrivo:', a.inbox.total_count, 'messaggi,', a.inbox.unread_count, 'non letti')"
```

Come leggere il risultato:
- **`OK, posta in arrivo: …`**: il collegamento va.
- **`401` / `Unauthorized`**: utente o password sbagliati (prova anche `EWS_AUTH=ntlm`).
- **errore di connessione o di certificato**: il TrueNAS non raggiunge `mail.example.com`. Usa l'IP della VM in `EWS_URL`, con `EWS_VERIFY_TLS=false`.

### 4. Avviare il container (app TrueNAS)

Apps → Discover Apps → menu ⋮ → **Install via YAML**, nome `grommunio-mcp`, e incolla il contenuto di `docker-compose.yml`. Il tag dell'immagine (`grommunio-mcp:1.16`) deve essere quello appena costruito.

Verifica:

```bash
curl -s http://127.0.0.1:8090/health && echo && sudo docker logs --tail 20 grommunio-mcp
```

Deve rispondere `ok`, e nei log devono comparire le righe `client <x>: casella …, accesso …`.

Nella scheda dell'app TrueNAS mostra sempre `Version: 1.0.0`: è la versione della scheda dell'app personalizzata, non dell'immagine. L'immagine in uso si vede con:
```bash
sudo docker inspect grommunio-mcp --format '{{.Config.Image}}'
```

### 5. nginx sulla VM grommunio

```bash
sudo cp nginx/mcp.conf /etc/nginx/conf.d/mcp.conf && sudo nginx -t && sudo systemctl reload nginx
```

Controlla nel file i percorsi del certificato e l'IP del TrueNAS. Il router non va toccato, perché la 443 arriva già a questo nginx.

Prova dalla LAN (sostituisci `SEGRETO_1` con `CLIENT_SECRET_1`):

```bash
curl -s https://mcp.example.com/SEGRETO_1/mcp -H 'Content-Type: application/json' -H 'Accept: application/json, text/event-stream' \
 -d '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"prova","version":"1"}}}' | head -c 300 ; echo
```

Nella risposta deve comparire `"serverInfo":{"name":"grommunio"`. Gli altri casi:
- `403` da nginx: IP non consentito per un livello `full`;
- `403` `Forbidden` dal server: il livello dichiarato non coincide con quello del segreto;
- `404`: segreto sbagliato;
- `502`: nginx non raggiunge il container.

### 6. Connettori

**Claude** (livello `full`): claude.ai → Impostazioni → Connettori → Aggiungi connettore personalizzato.
- URL: `https://mcp.example.com/<CLIENT_SECRET_1>`
- campi OAuth e intestazioni vuoti

**Grok** (livello `write`): grok.com/connectors → New Connector → Custom.
- URL: `https://mcp.example.com/<CLIENT_SECRET_2>`
- intestazione con chiave `X-MCP-Access` e valore `write`

Prova:
- chiedi a Claude `whoami`: deve rispondere `access: full`;
- chiedi a Grok di cancellare una mail di prova: deve rifiutare.

---

## Manutenzione

| Cosa | Come |
|---|---|
| Log | `sudo docker logs --tail 50 grommunio-mcp` |
| Modifica al `.env` | Apps → grommunio-mcp → **Edit** → **Save** (ricrea il container) |
| Nuova versione del codice | sostituisci `server.py`, poi `sudo docker build -t grommunio-mcp:<nuova> .`, poi nell'app Edit → `image: grommunio-mcp:<nuova>` → Save. Tieni la versione precedente finché la nuova non è verificata |
| Tornare indietro | Edit → rimetti il tag precedente → Save |
| Pulizia vecchie immagini | `sudo docker rmi grommunio-mcp:<vecchia> && sudo docker image prune -f` |
| Aggiungere un client | tre righe `CLIENT_*_<x>` nel `.env`, Edit → Save, nuovo connettore con l'intestazione giusta |
| Cambiare un segreto | vedi sotto |
| Spegnere un client | togli le sue righe dal `.env`, Edit → Save |
| Spegnere tutto | `sudo docker stop grommunio-mcp`, oppure ferma l'app |

**Cambiare il segreto di un client** (`X` = suffisso):

```bash
X=2 && cd /mnt/tank/apps/grommunio-mcp && \
grep -q "^CLIENT_SECRET_$X=" .env || { echo "STOP: CLIENT_SECRET_$X non trovato"; false; } && \
S=$(openssl rand -hex 24) && sudo sed -i "s|^CLIENT_SECRET_$X=.*|CLIENT_SECRET_$X=$S|" .env && \
echo "Nuovo URL: https://mcp.example.com/$S" ; unset S X
```

Poi Edit → Save sull'app e aggiorna l'URL nel connettore. nginx non va toccato.

Se cambi la password dell'account di servizio, aggiornala in `EWS_PASSWORD` e fai Edit → Save.

## Note tecniche

- **Date MAPI**: grommunio non restituisce sempre `DateTimeReceived/Sent`, quindi il server legge le proprietà MAPI usate da Outlook. grommunio le scrive con 7 cifre decimali (`…30.522427100Z`), che `exchangelib` non riconosce: `server.py` toglie i decimali prima di interpretarle. Se il server rifiuta comunque quelle proprietà, la lettura riprova senza.
- **Ricerca**: se il filtro lato server non funziona, ripiega su una ricerca locale sugli ultimi 1000 messaggi.
- **Allegati in lettura**: il client MCP di claude.ai accetta solo testo e immagini, quindi gli allegati vengono convertiti nel container (`documents.py`). `get_attachment` restituisce:
  - **PDF**: testo pagina per pagina; le pagine senza testo (scansioni) arrivano come immagine, subito dopo il segnaposto della loro pagina. `as_images=true` manda tutte le pagine anche come immagini (grafici, timbri, impaginazione);
  - **fogli di calcolo** (xlsx, xls, ods): un blocco per foglio, una riga di testo per riga del foglio con le celle separate da tabulazione (come un CSV, ma con la tab perché la virgola è il separatore decimale); date in formato ISO, formule con il valore calcolato. Ogni foglio conta come una pagina per `pages`; `rows='1001-2000'` (numeri di riga del foglio) legge solo quelle righe e ripete in testa l'intestazione del foglio;
  - **Word** (docx, doc), **PowerPoint** (pptx, ppt), **OpenDocument** (odt, odp), **RTF**, testo, csv, html: testo, con titoli, elenchi e tabelle (celle separate da tab). Se un documento Office contiene quasi solo immagini, arrivano anche quelle. I file di testo arrivano così come sono (convertiti solo in Unicode); l'HTML diventa testo leggibile;
  - **email allegate** (.eml e Outlook **.msg**): intestazioni, testo ed elenco degli allegati, che si aprono con `inner_path` (anche un .msg dentro un .msg);
  - **immagini** (jpg, png, gif, webp, bmp, TIFF a più pagine, HEIC): immagine, ridotta a 2000 pixel sul lato lungo se più grande;
  - **archivi** (zip, 7z, rar, tar, tar.gz/bz2/xz, gz, cab, iso): elenco dei file. `inner_path=['cartella/file.pdf']` legge un file dell'archivio (per un archivio dentro un archivio, un elemento per livello: `['a.zip', 'b.zip', 'file.xlsx']`); `all_files=true` li legge tutti in una risposta;
  - `pages` (`'1-3,7'`) sceglie pagine, diapositive o fogli (per numero) in tutti i formati. Per Word (docx) e OpenDocument (odt) valgono le pagine salvate nel file: Word e LibreOffice, salvando, segnano dove cadevano le interruzioni di pagina, oltre a quelle inserite a mano. Se il file non le contiene (documenti generati da programmi, testo, RTF, email) le pagine sono pezzi di circa `PAGE_CHARS` caratteri (predefinito 3000, circa una pagina stampata), e la risposta lo dice; `text_only=true` restituisce solo il testo, senza immagini; `password` apre PDF e archivi protetti (anche zip AES); `raw=true` restituisce il file originale come risorsa incorporata, per i client che la sanno leggere.

  Per risposta: al massimo `MAX_DOC_CHARS` caratteri (predefinito 60.000) e `MAX_DOC_IMAGES` immagini (predefinito 8); oltre, la risposta si ferma **sempre a una pagina, diapositiva o riga completa** e l'avviso finale dice esattamente cosa chiedere per continuare senza rileggere niente: `pages='5-'`, oppure per i fogli `pages='2', rows='851-'` (con l'eventuale seguito per gli altri fogli). Se si erano chieste pagine sparse (`'1-3,7'`) l'avviso indica solo quelle che mancano. Un documento Word con solo poche interruzioni manuali (e quindi "pagine" enormi) viene diviso in pagine di circa `PAGE_CHARS` caratteri, così nessuna pagina supera il limite. Allegati e file estratti fino a `MAX_GET_ATTACH_MB` (predefinito 20 MB). 
- **Allegati da URL (protezione SSRF)**: il container sta nella LAN, quindi `attach_url` accetta solo indirizzi IP pubblici. Rifiuta 192.168.x, 10.x, 172.16-31.x, 127.x, 169.254.x, 100.64.x e gli IPv6 locali, con un controllo dopo la risoluzione DNS e a ogni redirect (massimo 5). La connessione usa l'IP già controllato, così un nome non può cambiare indirizzo tra controllo e download. Gli altri limiti: niente indirizzi con utente e password, timeout di 60 s per operazione e 180 s in tutto, interruzione appena si supera il limite di dimensione.
- **Allegati in uscita**: il messaggio viene prima salvato in Bozze, poi gli si aggiungono gli allegati e infine viene inviato (copia in Posta inviata). È la sequenza che funziona con qualsiasi server EWS. In base64 un file pesa circa un terzo in più, quindi 20 MB di allegati sono circa 27 MB di richiesta: per questo nginx ha `client_max_body_size 30m` e il container `mem_limit: 512m`.
- **Variabili superate**: `MCP_SECRET` e `MCP_MAILBOXES` sono ancora accettate per compatibilità, sempre con livello `full`. Preferisci le righe `CLIENT_*`.
