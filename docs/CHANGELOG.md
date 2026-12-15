# Changelog

## [2026-12-15] — Datum uzavření zůstává na dni podpisu klientem
- Automatizace „LUNASTAV: Smlouva podepsana" (serverová akce 1369) po podpisu firmou znovu nastavovala příležitost na Vyhráno, i když už vyhraná byla; Odoo tím přepsalo Datum uzavření na den podpisu firmy a výhra se ve filtru podle data uzavření objevila i v jiném měsíci
- Nově se Vyhráno nastaví jen u příležitosti, která ještě vyhraná není; stav objednávky, přílohy a zpráva v chatteru beze změny
- V Odoo už nasazeno; dříve posunutá data se tím neopravují

## [2026-12-10] — Nabídky: bez materiálu nejde uložit
- Oprava: nabídka se dala uložit se zaškrtnutou střechou / stropem / šikminami bez vybraného materiálu; náhled ve formuláři ukazoval správnou cenu, ale v Odoo se uložila jen doprava (např. „Celkem 184 Kč")
- Před uložením se nově kontroluje materiál a plocha každého zaškrtnutého typu a u oken alespoň jedna položka (ve formuláři i na serveru)
- Pojistka: pokud se cena spočítaná serverem liší od ceny ve formuláři o víc než 2 Kč, nabídka se neuloží a formulář ukáže obě částky

## [2026-12-09] — Nabídky: uložení variant formuláře bez vytvoření objednávky
- Objednávkový formulář: tlačítko „Uložit jako nabídku" uloží vyplněný formulář pod zvoleným názvem (např. „Varianta A – strop a okna"); objednávka se nemění, nevzniká PDF ani nové číslo
- Ukládá se to, co určuje cenu: typy prací, materiály, plochy, okna a dveře, příslušenství, vlastní položky, volba s dotací / bez dotace, popis díla, stavební připravenost a termíny; osobní údaje klienta se neukládají a při načtení zůstávají z objednávky
- Pro uložení stačí alespoň jedna položka s cenou; datum narození, e-mail ani termíny nejsou potřeba (kontrolují se až při vytvoření objednávky)
- Tlačítko „Načíst nabídku" (dříve „Načíst šablonu") ukáže nahoře uložené nabídky tohoto klienta (název, datum, s/bez dotace, položky, celkem, dotace, konečná cena) s tlačítky Načíst / Přejmenovat / Smazat, pod nimi zůstávají šablony ze starších zakázek
- Po načtení nabídky formulář přepočítá cenu podle aktuálního ceníku; pokud se liší od ceny při uložení, zobrazí upozornění s oběma částkami
- Nabídky se ukládají v Odoo k příležitosti (nový model `x_cz_nabidka`, `setup_nabidky.py`); v příležitosti je záložka „Nabídky" (jen když nějaké existují), kde lze nabídky přejmenovat a mazat
- Formulář dodatku se nemění

## [2026-11-05] — Datum narození a e-mail jsou povinné
- Objednávkový formulář i formulář dodatku: bez platného data narození (DD.MM.RRRR) a e-mailu nejde odeslat; oba jsou v seznamu „Před odesláním doplňte", tlačítko je neaktivní a prázdnou hodnotu odmítne i server

## [2026-11-04] — Objednávkový formulář se otevře vyplněný
- Tlačítko „Objednávkový formulář" u objednávky, která už má položky, otevře formulář vyplněný údaji objednávky; okno „Zakázka s dotací?" se neukáže (volba se vezme z objednávky)
- Zdroj: poslední uložený stav formuláře této objednávky, pokud stále odpovídá položkám v objednávce; jinak se formulář složí z položek objednávky (nově včetně oken a dveří, příslušenství a služeb, adresy realizace, termínu; `okna.rebuild_from_lines`, `_order_form_prefill`)
- Stav formuláře se ukládá už při náhledu (`kind: preview` v `orders_log.jsonl`), takže přežije zavření stránky i restart služby, včetně e-mailu, telefonu a data narození zadaných před potvrzením; do seznamu šablon se tyto záznamy nedostanou
- Popis díla a stavební připravenost: pokud se text v objednávce liší od automatického, zobrazí se text z objednávky a tlačítko nabídne „Obnovit automatické vyplňování"
- Zůstává: ceny se při novém odeslání počítají podle aktuálních pravidel; stará okna zadaná v m² se z položek nedají složit (sekce se otevře prázdná); dodatek nově přebírá i okna složená z položek

## [2026-10-26] — Oprava: volba „Bez dotace" se na server nepřenesla
- Formulář posílal u „Bez dotace" prázdnou hodnotu a FastAPI ji nahradil výchozí „1" (s dotací). Následky: pole „Objednávka s dotací?" by z formuláře bylo vždy S dotací a uložený stav formuláře (návrat z náhledu, šablony) vždy „s dotací". Ceny zasažené nebyly (dotaci počítá prohlížeč). Nově se posílá „0".

## [2026-10-21] — Objednávka s dotací? na příležitosti a objednávce
- Nové pole „Objednávka s dotací?" (S dotací / Bez dotace) na příležitosti i objednávce, jen pro čtení, změny se zapisují do chatteru; na SK skryté (`setup_objednavka_s_dotaci.py`)
- Příležitost: pole je místo „Realizace:" (x_studio_realizace je jen skryté, 25 odkazů na úkoly zůstává v datech); vyplní se až při podpisu objednávky — S dotací, pokud má kterákoli podepsaná objednávka příležitosti Výši dotace > 0, jinak Bez dotace (automatizace 105 „LUNASTAV CZ: Objednávka s dotací? při podpisu objednávky")
- Objednávka: pole hned vedle zákazníka; zapíše ho objednávkový formulář podle volby s dotací / bez dotace, při podpisu se doplní, pokud je prázdné
- Vyhledávání: filtry „S dotací" / „Bez dotace" a seskupení podle „Objednávka s dotací?" v příležitostech (pipeline) i v nabídkách / objednávkách
- Sloupec „Objednávka s dotací?" v seznamech: u příležitostí volitelný a skrytý (zapne se v nabídce sloupců), u nabídek / objednávek zobrazený
- Zpětně vyplněno bez záznamů v chatteru: 1 332 příležitostí S dotací, 80 Bez dotace (příležitosti s podepsanou objednávkou); objednávky 1 649 S dotací, 114 Bez dotace, 119 prázdných (bez řádků) zůstává prázdných

## [2026-10-20] — Datum narození z formuláře, poznámky v chatteru
- Datum narození: zadané datum ve formuláři (objednávka i dodatek) má vždy přednost — je ve smlouvě a při potvrzení se zapíše do kontaktu, i když už kontakt nějaké datum měl
- Změna telefonu nebo data narození se při potvrzení zapíše jako poznámka do chatteru kontaktu (a u objednávky i do chatteru objednávky; dodatek objednávku nemění), např. „Údaje klienta upraveny z objednávkového formuláře (P262461): telefon „…" → „605 306 030"; datum narození 20.03.1952 → 21.03.1952." — `_write_client_patch()`

## [2026-10-20] — Telefon z formuláře, haléřové rozdíly ve smlouvě
- Telefon: zadaný telefon ve formuláři (objednávka i dodatek) má vždy přednost — je ve smlouvě a při potvrzení se zapíše do kontaktu, i když už kontakt nějaký telefon měl (dřív se zapsal jen do prázdného kontaktu a smlouva měla starý)
- Záloha, doplatek a konečná cena se počítají z celkové ceny přesně tak, jak ji spočítá Odoo a vytiskne smlouva (celé Kč); dřív se mohly lišit o 1 Kč (např. Celkem 210 290, dotace 210 000, konečná cena 289). Doplatek = celkem − záloha. Pokud by přesný výpočet selhal (neznámá daň), použije se původní součet.

## [2026-10-19] — Neplatné datum narození, korespondenční adresa zhotovitele
- Oprava: potvrzení objednávky spadlo, když bylo datum narození zadané jako „00.00.0000" (Odoo odmítlo datum 0000-00-00 při zápisu do kontaktu; objednávka P262442). Datum narození se nově kontroluje už před náhledem — ve formuláři (hláška) i na serveru (`_dob_iso`): prázdné, nebo platné datum DD.MM.RRRR od roku 1900; povoleny i mezery a lomítka („5. 3. 1958", „5/3/1958"). Totéž v dodatku.
- Smlouva i dodatek: v bloku zhotovitele pod sídlem řádek „Korespondenční adresa: Gočárova třída 227/50, 500 02 Hradec Králové"

## [2026-10-16] — Korespondenční adresa
- Formulář objednávky i dodatku: zaškrtávátko „Korespondenční adresa se shoduje s adresou trvalého bydliště" (výchozí zaškrtnuto); po odškrtnutí pole „Korespondenční adresa"; ukládá se do šablon a návratu z náhledu
- Odoo: nové pole `x_korespondencni_adresa` (sale.order) v záložce Smlouva o dílo pod Adresou realizace — pohled „LUNASTAV: sale.order form — korespondenční adresa" (`setup_korespondencni_adresa.py`); formulář zapíše „Shodná s trvalou adresou" nebo zadanou adresu
- Smlouva i dodatek: řádek „Korespondenční adresa: …" pod „Trvale bytem/Se sídlem" (šablony `Smlouva-LUNASTAV-vzor.docx`, `Dodatek-LUNASTAV-vzor.docx`); starší objednávky bez pole → „Shodná s trvalou adresou"; dodatek pole do objednávky nezapisuje

## [2026-10-15] — Bez příplatku za služby; pochozí plocha zdarma podle plochy izolace
- Zrušen příplatek +5 % na výplně za nezaškrtnuté základní služby (ceny oken zůstávají +19 %)
- Pochozí plocha / lávka zdarma úměrně ploše foukané izolace (střecha + strop + šikminy, Thermofloc / Supafil): pod 50 m² nic, 50 m² → 4 m² zdarma, lineárně až 100 m² a víc → 12 m² zdarma (např. 75 m² → 8 m²); `pochozi_free_m2()`
- Řádek zdarma v objednávce: „… – zdarma (k zateplení foukanou izolací)"
- Cena pochozí plochy / lávky v náhledu počítána z množství na řádcích (lávka zdarma zaokrouhlená na 0,01 m), aby seděla s Odoo

## [2026-10-14] — Okna: přirážky, sleva za kombinaci s izolací, text v popisu díla
- Všechny ceny oken a dveří (výplně, parapety, žaluzie, sítě, základní i další služby) jsou o 19 % vyšší než ceník Úsporami; výjimkou jsou vchodové dveře 1-křídlé (naše původní cena dveří) — `okna.MARKUP`
- Za každou nezaškrtnutou základní službu (montáž, demontáž, likvidace, zednické zapravení) +5 % na výplně (okna, balkónové a vchodové dveře, i vchodové dveře 1-křídlé); příslušenství a služby beze změny — `okna.prirazka()`
- Okna/dveře spolu se zateplením: sleva 5 000 Kč (cena izolace pod 1 500 Kč/m² vč. DPH) nebo 10 000 Kč (od 1 500 Kč/m²); rozhoduje efektivní cena za m² z náhledu, při více typech izolace ta nejvyšší; platí s dotací i bez ní
- Sleva je zapracovaná do slevy % na řádcích oken (místo 3 % např. 4,23 %), takže je vidět ve „Slevě" ve smlouvě; protože Odoo ukládá slevu na 2 desetinná místa, sedí na pár korun (např. −4 990 Kč místo −5 000 Kč); v náhledu ceny vlastní řádek „sleva na okna a dveře za kombinaci s izolací"
- Opraven popisek „Konstrukce pochozí plochy"
- Popis díla: při oknech/dveřích věta „Cenová kalkulace na okna / dveře / okna a dveře je indikativní…"; popis se nově aktualizuje i po přidání/odebrání položky

## [2026-10-14] — Pochozí plocha / revizní lávka: 12 m² zdarma místo slevy 12 %
- Zrušena pevná sleva 12 %: pochozí plocha 750 Kč/m² vč. DPH, revizní lávka 468,75 Kč/m vč. DPH (1 m = 0,625 m²)
- Při zateplení foukanou izolací (Thermofloc, Supafil; střecha + strop + šikminy dohromady) od 100 m² je prvních 12 m² pochozí plochy / lávky zdarma (nejdřív pochozí plocha, pak lávka); stříkaná izolace se do 100 m² nepočítá
- Zdarma část je v objednávce i smlouvě samostatný řádek se slevou 100 % („… – zdarma (zateplení foukanou izolací od 100 m²)"); v náhledu ceny „(12 m² zdarma)" u pochozí plochy / lávky
- Dodatek / načtení ze zakázky sečte množství z obou řádků

## [2026-10-12] — Volba s dotací / bez dotace při otevření formuláře
- Po otevření objednávkového formuláře se nejdřív zobrazí okno „Zakázka s dotací?" s volbami **S dotací NZÚ** / **Bez dotace**
- Zaškrtávátko „Zákazník čerpá dotaci NZÚ" nahrazeno řádkem se zvolenou možností a tlačítkem „Změnit" (znovu otevře volbu)
- Pole „Zbývající dotace (Kč)" je u zakázky bez dotace skryté
- Volba se neptá při návratu z náhledu (formulář si ji pamatuje) ani v dodatku (převezme se ze smlouvy); načtení šablony zvolenou možnost nemění

## [2026-10-06] — Okna: cena vchodových dveří, plocha, záporné hodnoty
- Vchodové dveře 1-křídlé za původní cenu dveří: 23 277,77 Kč/m² vč. DPH (20 783,72 Kč/m² bez DPH) podle skutečné plochy, všechny povrchy (900 × 2000 = 41 900 Kč); uloženo v `okna_cenik_2026.json` → `overrides`, rozsah rozměrů se dál kontroluje podle ceníku
- Plocha výplně v m² v editoru (za kus i celkem) a u každé položky, pod seznamem celková plocha oken a dveří
- Tlačítko přejmenováno na „Přidat okna / dveře s danými parametry"
- Záporná čísla nelze zadat v žádném číselném poli formuláře (klávesa „−" blokovaná, vložená záporná hodnota se převede na kladnou); server záporné množství odmítne; vlastní položky s nulovým/záporným množstvím nebo cenou se nezapočítají do součtu

## [2026-10-06] — Příslušenství oken podle rozměru výplně
- Délka parapetu se předvyplní šířkou výplně (v m), šířka a výška žaluzie a sítě rozměrem výplně; mění se s rozměrem výplně, dokud uživatel hodnotu sám nepřepíše

## [2026-10-06] — Nový dodatek z příležitosti
- Tlačítko „Nový dodatek" na CZ příležitosti vedle „Nová objednávka" (skryté na SK příležitostech, archivovaných a bez objednávek)
- Otevře formulář dodatku k objednávce se smlouvou (Objednávka odeslána / podepsána); má-li příležitost takových objednávek víc, nabídne výběr; bez takové objednávky zobrazí vysvětlení
- Nový endpoint `GET /dodatek-form/from-lead?lead_id=`; v Odoo server action „Nový dodatek" + pohled „LUNASTAV: crm.lead form — Nový dodatek" (`setup_dodatek.py`)

## [2026-10-06] — Kalkulačka oken a dveří (ceník Úsporami 2026)
- Sekce „Okna" a „Dveře" nahrazeny jednou sekcí **„Okna a dveře"** — kalkulačka převzatá z portálu Úsporami (Okna napřímo): typ výplně (okno 1/2/3-křídlé, balkónové dveře 1/2-křídlé, vchodové dveře 1/2-křídlé), povrch (bílá / dekor 1-stranný / dekor 2-stranný), šířka × výška, počet ks, sklo (informativní), příslušenství na položku (parapet vnitřní PVC, žaluzie, síť), seznam položek s úpravou/odebráním
- Ceny z ceníku 2026 (`okna_cenik_2026.json`, bez DPH): rozměr se zaokrouhluje nahoru na nejbližší bod ceníku, mimo rozsah ceníku položku nelze přidat
- Základní služby za běžný metr (montáž, demontáž PVC, likvidace, zednické zapravení) — bm se počítají z obvodu výplní, lze přepsat; „Další služby" (33 položek ceníku) v rozbalovacím panelu
- Odoo produkty v kategorii Okna s DPH 12 % G: 4010A–C okna, 4011A–B balkónové dveře, 4012A–B vchodové dveře, 4020 parapet, 4021 žaluzie, 4022 síť, 4030–4033 základní služby, 4039 další služby (`setup_okna_products.py`); každá položka/služba je samostatný řádek s popisem (typ, povrch, rozměr, sklo)
- Server ceny vždy přepočítá z ceníku (`okna.py`), ceny z prohlížeče nepoužívá; kosmetická sleva 3 % na všech řádcích; součet oken počítán stejně jako Odoo (zaokrouhlení po řádcích), takže náhled, záloha/doplatek i smlouva sedí na korunu
- Dotace 8 000 Kč/m² z plochy výplní (šířka × výška × ks), okna i dveře; u zakázky jen s okny/dveřmi platí 80 / 20
- Původní ceny (okna 9 000 / 9 900 / 10 800 Kč/m², žaluzie a sítě 1 000 Kč/m², dveře 4100 23 277,77 Kč/m²) uloženy v `docs/Puvodni ceny oken a dveri.md`; staré produkty zůstávají kvůli starším objednávkám
- Uložené formuláře starších objednávek (okna v m²) se při načtení šablony / dodatku přenesou bez oken — okna je třeba zadat znovu v kalkulačce

## [2026-10-05] — Dodatek ke smlouvě o dílo
- Nové tlačítko na objednávce „Otevřít formulář pro generaci dodatku" (objednávky ve stavu Odesláno / Prodejní objednávka, tj. se smlouvou)
- Formulář dodatku = objednávkový formulář bez Popisu díla, Adresy realizace, Termínu dokončení a Stavební připravenosti; navíc pole „Datum uzavření původní smlouvy" (předvyplněno z dokončeného podpisu smlouvy)
- Předvyplnění: poslední uložený stav formuláře dané objednávky (`orders_log.jsonl`), jinak rekonstrukce z řádků objednávky (produkty, množství, tloušťky, vlastní položky, záloha/doplatek, dotace)
- Objednávka v Odoo se nemění: řádky a částky dodatku se počítají v aplikaci stejně jako Odoo (daně dle produktu, zaokrouhlení po skupinách daní) a ukládají se do záznamu `x_cz_dodatek` (+ `x_cz_dodatek_line`)
- PDF ze šablony `Dodatek-LUNASTAV-vzor.docx` (`contract.generate_dodatek`); doplněn řádek „V {obec} dne {datum}" a skrytá kotva pro podpisové pole
- Číslování `DCZ` + rok + 4 číslice (ir.sequence `lunastav.cz.dodatek`, roční řada): 2026 od DCZ260200, každý další rok od 0001; číslo se spotřebuje až po potvrzení
- Podpis přes Odoo Sign jako u smlouvy (reference = číslo dodatku, `sign.request.x_cz_dodatek_cislo` / `x_cz_smlouva_cislo`); e-maily: rozšiřující pohledy na šablonách 1289/1291 (text pro dodatek), smlouvy i SK dodatky beze změny
- Automatizace: „LUNASTAV CZ: Dodatek podepsán" (podepsané PDF + certifikát na objednávku, kontakt a příležitost, stav Podepsáno), „Certifikát dodatku", „Dodatek zrušen"; smluvní automatizace (P2…/OP-…) dodatky ignorují
- Náhled dodatku jako obrázky stran (stejně jako u smlouvy, kvůli iOS) + odkaz „Otevřít PDF"
- Záložka „Dodatky" na objednávce, menu Prodej > Objednávky > Dodatky; setup skript `setup_dodatek.py`

## [2026-10-05] — Podpisová pole na smlouvě
- Podpisová pole se umisťují podle skryté kotvy (◆) v podpisovém rámečku, ať skončí na kterékoli stránce — dříve se předpokládala poslední strana a při přetečení (P261977) skončila pole na prázdné stránce
- Podpisový blok (řádek „V … dne …" + tabulka Jméno/podpis/Objednatel–Zhotovitel) se už nerozdělí mezi dvě stránky
- Řádek „V {obec} dne {datum}": místo 7 tabulátorů jeden tabulátor na pevnou pozici — dlouhý název obce už nezalomí datum

## [2026-09-28] — Oprava náhledu smlouvy (výpadek po zobrazení)
- Strany náhledu se vykreslují postupně jedna po druhé a ukládají se k náhledu — knihovna pro vykreslování PDF nesnese souběžné volání; prohlížeč si vyžádal všechny strany najednou, služba spadla a náhled pak hlásil „Preview not found or expired"

## [2026-09-28] — Náhled smlouvy funguje na iPhonu
- Náhled PDF před potvrzením se zobrazuje jako obrázky jednotlivých stran místo vloženého PDF — Safari na iOS ve vloženém PDF ukázal jen první stranu a nešlo listovat dál
- Nad stranami odkaz „Otevřít PDF" pro zobrazení původního PDF v nové záložce
- Nový endpoint `GET /order-form/preview-page/{token}/{page}` (PNG strany, stejná platnost jako náhled)

## [2026-09-25] — Doprava podle křestního jména, oprava dotace u dveří
- Doprava a manipulace: místo náhodné částky 200–300 Kč vzorec 100 + 21 × délka křestního jména klienta (Jan = 163 Kč, Magdaléna = 289 Kč); náhled ve formuláři se přepočítá při změně jména
- Oprava: u dveří se dotace odečítala dvakrát („Konečná cena po odečtení dotace" vycházela příliš nízko) — dveře se nyní vracejí na plnou ceníkovou cenu stejně jako okna

## [2026-09-24] — Tlačítko v e-mailu k podpisu
- Tlačítko „Podepsat smlouvu" přejmenováno na „ZOBRAZIT DOKUMENT", větší písmo (18 px, bez zalamování na mobilu)

## [2026-09-17] — Opravy načítání šablony

- Zbývající dotace (Kč) se při načtení šablony nepřepíše — zůstává hodnota aktuální zakázky
- Termín dokončení (radio 30/60/90 dní) se nyní správně předvolí dle šablony
- Textová pole (Popis díla, Termín dokončení, Stavební připravenost) přejdou do manuálního režimu jen tehdy, když byl text v původní zakázce skutečně ručně upraven; jinak se automaticky přegenerují z nových parametrů
- Kód produktu pro vlastní položky přejmenován z `CUSTOM` na `XXX` (Odoo i aplikace)
- Oprava JS SyntaxError bránícího načtení stránky (chybné escapování uvozovek v Python f-stringu)
- Oprava pole `product_uom` → `product_uom_id` pro Odoo 19.2

## [2026-09-17] — Šablony zakázek (historie)
- Tlačítko „Načíst šablonu" v záhlaví formuláře otevírá overlay s vyhledáváním v logu zakázek
- Vyhledávání (debounce 300 ms) prohledává: číslo zakázky, jméno klienta, příležitost, obchodník
- Načtení šablony zkopíruje pracovní parametry (typy, materiály, množství, termín, dotace, vlastní položky) ale **ne** kontaktní údaje klienta — formulář zůstává namířen na aktuální zakázku
- Log zakázek: `orders_log.jsonl` na Railway persistent volume (`LOG_DIR` env var, fallback: adresář skriptu)
- Nové endpointy: `GET /order-form/history/search`, `GET /order-form/history/load/{log_id}`
- Skript `backfill_log.py` — zpětné doplnění zakázek z Odoo (identifikace přes přílohu Smlouva_*.pdf, rekonstrukce parametrů z řádků zakázky)
- Suffix produktů: A = Střecha, B = Strop, C = Šikminy — backfill i formulář správně rozlišuje všechny tři typy
- Backfill: tloušťky a textová pole (termin, popis díla) zůstávají prázdné — nelze rekonstruovat z řádků zakázky

## [2026-09-16] — Náhled PDF před potvrzením objednávky
- Po odeslání formuláře se zobrazí stránka s iframe náhledem vygenerované smlouvy (PDF)
- Dvě akce: „Zpět na formulář" (obnoví všechna pole včetně vlastních položek) a „Potvrdit a odeslat k podpisu"
- Nic se nezapisuje do Odoo (žádná příloha, žádný podpisový požadavek, žádný e-mail) dokud uživatel nepotvrdí
- Draft uložen v paměti serveru pod UUID tokenem (TTL 2 hodiny), automaticky čištěn
- Nové endpointy: `POST /order-form/confirm`, `GET /order-form/preview-pdf/{token}`
- Skrytý parametr `draft` na GET `/order-form` — JS pre-fill obnoví celý stav formuláře ze snapshotu

## [2026-09-16] — Vlastní položky v objednávkovém formuláři
- Nová sekce „Vlastní položky" ve formuláři — uživatel může přidávat libovolný počet řádků s popisem, množstvím, měrnou jednotkou (ks / m / m²) a jednotkovou cenou bez DPH
- Vlastní položky se zobrazují v hlavní sekci produktů zakázky spolu s ostatními řádky; DPH 12 % je přidáno automaticky
- Bez slevy, bez dotace — cena zadaná uživatelem je cenou k úhradě
- Přidán nový produkt v Odoo (kód CUSTOM, id=80, typ=service, 12% G) pro záznamy objednávkových řádků; UoM se nastavuje per-řádek dle výběru uživatele
- Vytvořen setup skript `setup_custom_product.py` pro prvotní vytvoření produktu

## [2026-09-07] — Oprava kalkulace ceny pro Dveře a text Popisu díla
- Oprava: při výběru pouze typu Dveře se nezobrazoval náhled ceny a formulář hlásil „Vypočítejte cenu před odesláním" — `hasDoors` bylo v `calc()` deklarováno až za časným `return`, takže `inp_elig_doors` zůstalo 0
- Popis díla pro dveře změněn na „Výměna dveří o výměře X m²." (místo verbose věty)

## [2026-09-03] — Dokončení tlačítka Stažení příloh
- Tlačítko přejmenováno z „Přílohy" na „Stažení příloh" — na formuláři kontaktu i CRM příležitosti
- Skryt button „Jít na Webovou stránku" (is_published, widget website_redirect_button) — tlačítko Stažení příloh se nyní zobrazuje přímo v button_boxu bez rozbalovacího Více
- Oprava pádu endpointu pro jména s non-latin-1 znaky (např. Š): přidán flag `re.ASCII` do `re.sub` generujícího název ZIP souboru v hlavičce Content-Disposition

## [2026-09-03] — Oprava Railway URL + tlačítko „Přílohy" na CRM příležitosti
- Opravena chybná URL `lunastav-production` → `lunastav-orders-production` v server action i docs
- Endpoint přejmenován na `/download-attachments?model=<model>&record_id=<id>` — generický pro jakýkoli model
- Tlačítko „Přílohy" přidáno i na formulář CRM příležitosti (crm.lead, server action id=1383, view id=4659)

## [2026-09-03] — Tlačítko „Přílohy" na kartě kontaktu
- Nový endpoint Railway `GET /download-partner-attachments?partner_id=&key=` — stáhne všechny binární přílohy kontaktu jako ZIP soubor
- Na formuláři kontaktu (res.partner) přidán smart button „Přílohy" (fa-download) — volá ir.actions.server id=1382, který vrátí act_url → Railway → stažení ZIPu v novém tabu
- Přílohy jsou deduplikovány (pokud mají více souborů stejný název)

## [2026-09-02] — Sloupec Kontakt v Podpisech a CRM s klikatelným avatarem
- Widget `many2one_avatar_user` funguje i na polích many2one → res.partner (nejen res.users) a jeho click handler obchází interceptor řádku — tím se odblokoval klikatelný avatar
- Sloupec přejmenován z „Klient" na „Kontakt" v přehledu Podpisů (sign.request list view id=4654)
- Nový sloupec „Kontakt" přidán do přehledu CRM příležitostí (crm.lead list view id=4655) — zobrazuje `partner_id` s `widget="many2one_avatar_user"`, kliknutí na avatar otevře kontaktní stránku

## [2026-09-02] — Klient jako klikatelný odkaz v přehledu podpisů
- `x_client_partner_id` (many2one → res.partner, uložené, id=30420) přidáno na sign.request; doplněno zpětně do 95 záznamů z role Objednatel (role_id=15)
- Sloupec Klient v přehledu podpisů je nyní klikatelný odkaz přímo na kontakt v Odoo — vyžaduje tři obezličky sign_list validace: (a) `column_invisible` companion pro many2one, (b) `x_client_name` char musí být v kombinovaném arch (skrytý), (c) view musí být nový CREATE, ne WRITE na stávající
- Ve formuláři podpisu je `x_client_partner_id` přidáno před pole Dokument jako záložní klikatelný odkaz
- `_create_sign_request()` nyní zapisuje `x_client_partner_id` při vytváření nových žádostí

## [2026-09-02] — CRM fáze Podepsáno při podpisu klienta
- Automatizace 58 (LUNASTAV: Dilci podpis) rozšířena: po podpisu klienta (Objednatel, role=15) se propojená CRM příležitost přesune do fáze Podepsáno (id=6)
- Chráněné fáze: Vyhráno (id=4) a Žádost o dotaci schválená (id=7) — fáze se nikdy neposune zpět
- Podpis Lukáše Najmana (Zhotovitel) změnu fáze nespouští
- Zpráva do chatteru („Částečný podpis přijat…") se nyní přidává jak k zakázce, tak k CRM záznamu

## [2026-09-02] — Dotace pro Dveře (stejná jako Okna)
- Dveře jsou nově zapojeny do dotačního fondu: fDoors = GRANT_RATE.windows × qDoors (8 000 Kč/m²)
- grantPerM2Doors počítán proporcionálně stejně jako grantPerM2Win; eligible_doors = katalogová cena − dotace na m²
- Náhled zobrazuje efektivní cenu po dotaci; na objednávkový řádek v Odoo jde katalogová cena

## [2026-09-02] — Typ práce Dveře + oprava dotace Stropu v kombinaci
- Nový typ práce „Dveře" (fialová, mezi Šikminy a Okny): jedno pole — Plocha dveří (m²), výchozí hodnota 1,8
- Pevná cena 23 277,77 Kč/m² vč. DPH (1,8 m² = 41 900 Kč); kód produktu 4100; aplikována kosmetická sleva 3 %
- Dveře bez dotace; podmínka winOnly nyní zahrnuje i !hasDoors
- Pokud je Strop kombinován se Střechou nebo Šikminy, nastaví se eCeil na 750 Kč/m² (dotace plně pokrývá strop), oblast minimální sazby se ignoruje

## [2026-09-02] — Sloupec se jménem klienta v přehledu podpisů
- Přidáno uložené pole `x_client_name` (char) na `sign.request` v Odoo (field id=30418)
- Sloupec „Klient" přidán do listového pohledu podpisů (id=1311) přes XPath dědičný pohled (id=4634)
- `_create_sign_request()` nyní zapisuje `x_client_name` při vytváření
- Doplněno zpětně do všech 86 existujících žádostí o podpis z řádku předmětu e-mailu

## [2026-08-30] — Oprava výše kosmetické 3% slevy
- Pokud je skutečná sleva nižší než 3 %, katalogová základna se přepočítá na `amount_untaxed / 0,97`, aby zobrazená částka v Kč odpovídala přesně 3 % ze zobrazené katalogové ceny
- Opravuje nesrovnalost „Sleva: 3 % = 179 Kč" u zakázek Šikminy/Střecha s plnou dotací

## [2026-08-30] — Typ práce Šikminy
- Nový typ práce „Šikminy" (azurová, mezi Stropem a Okny ve formuláři)
- Stejné možnosti materiálu a logika dotace/ceny jako Střecha (GRANT_RATE.roof = 2 000 Kč/m²)
- Kód produktu používá příponu ‚A' (stejné produkty jako Střecha: 3000A, 3100A, 3200A)
- Režim winOnly aktualizován — zakázky Šikminy + Okna používají standardní rozdělení, nikoli vynucené 80/20
- Plocha šikminy zahrnuta do insul_area smlouvy a Popisu díla
