"""What a column is: by its name and by the look of its values together.

German and English names. When name and values disagree, the more careful kind wins: a column
called `source` that holds mails is a mail column. `why` is one of WHY, so it never holds a value.
"""
import re

PERSONAL = {"person", "mail", "phone", "address", "birth_date", "iban", "bank", "health", "ip"}
KINDS = PERSONAL | {"key", "id", "uuid", "code", "category", "flag", "number", "amount", "count", "date", "timestamp", "time", "text", "url", "other"}
WHY = ("name and shape", "name", "shape", "type", "never repeats", "few different values", "many different values", "long texts",
       "same values as a personal column", "same values as the key of another table")

# A few hundred frequent names are enough: one hit in five different values decides.
FIRST = set("""aaron adam adrian ahmed aisha alan albert alex alexander alexandra ali alice alina amelia amina amy ana andrea andreas andrew angela anja anke
ann anna anne annette anthony antonio anton arthur astrid ava axel ayse barbara beate ben benjamin bernd bettina birgit bjoern björn brian brigitte bruno
carl carla carlos carmen caroline catherine charles charlotte chiara chris christa christian christina christine christoph christopher claire clara
claudia clemens cornelia dagmar daniel daniela david deborah denise deniz dennis detlef diana diego dieter dirk dominik donald doris dorothea edward elena
elias elif elisabeth elizabeth elke ella ellen elsa emil emilia emily emma emre erich erik erika ernst esra eva fabian fatima fatma felix finn florian
francesca francis frank franz fred frederik frieda friedrich fritz gabriele george georg gerd gerhard gerda gisela giulia giovanni grace greta guenter
günter hanna hannah hans harald harry hasan heidi heike heinrich heinz helen helena helga helmut henri henry herbert hermann holger horst hugo hussein
ibrahim ida ilse ines ingo ingrid irene isabel isabella ivan jack jacob jakob james jan jana jane janina jannik jason jean jennifer jens jessica joachim
johan johann johanna john jonas jonathan jörg joerg jose josef joseph joshua juan judith julia julian juliane jürgen juergen jutta kai karen karin karl
karsten katharina katja katrin kemal kevin kim klara klaus konstantin kristina kurt lara lars laura lea leah lena leo leon leonard leonie lina linda lisa
lotte louis louise luc luca lucas lucia lucy ludwig luis luisa luise lukas luke lutz maja manfred manuel manuela marc marcel marco marcus marek margaret
maria marie marina mario marion mark markus marlene marta martha martin martina mary mathias matteo matthew matthias max maximilian mehmet melanie mia
michael michaela michel mila miriam mohamed mohammed monika moritz murat mustafa nadine nadja nancy natalia natalie nathalie nele nicholas nicolas nicole
niklas nils nina noah nora norbert olaf oliver olga olivia omar oskar oscar otto patricia patrick paul paula pauline pedro peter petra philip philipp
pierre pieter rachel rainer ralf ralph raphael rebecca regina reinhard renate rene richard rita robert robin roger roland rolf roman ronald rosa rosemarie
rudolf ruth ryan sabine samuel sandra sanne sara sarah sebastian silke silvia simon simone sofia sonja sophia sophie stefan stefanie stephan stephen steven
susan susanne sven svetlana sylvia tanja tara tatjana theo theodor theresa thomas thorsten till tim timo tina tobias tom torsten udo ulrich ulrike ursula
uta ute uwe valentin vanessa vera verena veronika victor victoria viktor vincent volker walter werner wilhelm willi william wolfgang yara yasmin yusuf
zeynep zoe""".split())
LAST = set("""müller mueller schmidt schneider fischer weber meyer meier maier mayer wagner becker schulz schulze hoffmann hofmann schäfer schaefer koch bauer richter
klein wolf schröder schroeder neumann schwarz zimmermann braun krüger krueger hartmann lange schmitt schmitz krause lehmann schmid werner köhler koehler
herrmann könig koenig walter huber kaiser fuchs peters lang scholz möller moeller weiß jung hahn schubert vogel friedrich keller günther guenther frank berger
winkler roth beck lorenz baumann franke albrecht schuster simon ludwig böhm boehm winter kraus martin schumacher krämer kraemer vogt stein jäger jaeger otto
sommer seidel heinrich brandt haas schreiber graf schulte dietrich ziegler kuhn pohl engel horn busch bergmann thomas voigt sauer arnold wolff pfeiffer
smith jones taylor williams brown davies evans wilson johnson roberts wright thompson robinson walker hughes edwards hall garcia martinez lopez gonzalez
hernandez perez sanchez ramirez rodriguez miller davis anderson jackson yildirim yıldırım öztürk ozturk oezdemir özdemir aydin aydın arslan dogan doğan kilic kılıç aslan kurt polat koc koç kowalczyk wisniewski wójcik kaminski zielinski szymanski lindqvist johansson
andersson karlsson nilsson hansen olsen larsen jensen nielsen pedersen petersen hoffman novák svoboda horvat popescu ionescu petrova smirnov kuznetsov silva santos oliveira pereira ferreira costa
romano colombo ricci marino greco leroy roux petit bernard dubois lefebvre michel fournier girard vandenberg dejong peeters janssens maes ali khan singh kumar patel sharma nguyen lee kim chen wang li zhang yilmaz kaya demir celik sahin yildiz
rossi russo ferrari esposito bianchi dubois durand dupont moreau laurent jansen devries bakker visser smit kowalski nowak novak ivanov petrov""".split())
LAST -= set("weiß schwarz braun klein lang jung winter sommer horn costa".split())        # colours, sizes and seasons are values of things
DISEASES = "hepatit|diabet|cancer|krebs|karzinom|asthma|influenza|covid|hiv|aids|depressi|epileps|tumor|tumour|pneumoni|arthrit|arthros|migrän|migraine|bronchit|infarkt|schizophren|dementia|demenz|allerg"
# Words of things. Two capitalised words with one of them are not taken for a person.
THINGS = set("""account active air app back bad bank bar basic big black blue board book box brown business call card care cash center central centre check city class
classic closed cloud club coffee company contract cost credit customer data day debit delivery desk digital direct dolls east email end error europe express fair
failed fast fee first food free fresh full garden general gift gold good grade green grey group half hard health high home hotel house in internal invoice item
kitchen knives large late level light line list long lost low machine mail main market medium member mobile modern money monthly mountain national new no non north
not of office old on one online open order other out over pack page paid pans part partner pay payment pending phone plan plus point post premium price print prime
private pro product project public purchase ready red refund region regular rent request return road room sale sales school second self sent service set shipping
shop short silver single size small social soft solid south special spring standard star start state status stock stop store street summer super support system
table tax team tea tech test the time to top total tools trade train transfer travel two type unit united up vip visit warehouse water web week west white wine winter
wood work world wrong yearly years yellow york young los san saint santa rio bad am neu neue alt alte offen bezahlt bar rechnung karte lager nord süd ost west gross groß
klein rot blau grün schwarz weiß bestellung versand gelb braun rosa lila silber beige orange pink purple dark privat kasse klinik haus filiale abteilung gruppe group schicht shift
sehr nicht noch schon teilweise vollständig fast nie immer kein keine mit ohne von zu im auf partially partly fully very never always almost with without done waiting progress hold
finance marketing legal logistics logistik operations engineering billing technical technik vertrieb einkauf verkauf verwaltung buchhaltung pflege labor sport technology analytics
research education returns quality production produktion qualität security sicherheit personal people management hr""".split())
WHO = set("team teams desk crew squad queue entry vendor gruppe group schicht shift zust zustaendigkeit zuständigkeit ansprechpartnerin ref referral owner".split())     # a column with this name often holds names

BY_NAME = {     # words in a column name; "a b" means both words
    "mail": "mail email emails mailadresse emailadresse",
    "iban": "iban",
    "birth_date": "birth birthday birthdate born dob geburt geburtstag geburtsdatum geb gebdat gebdatum sterbedatum death",
    "bank": "bic swift blz konto kontonummer kontonr kontoinhaber bankverbindung creditcard kreditkarte kartennummer cardnumber cvv cvc sortcode routing",
    "phone": "phone telephone telefon telefonnummer tel mobile mobil handy handynummer fax cell cellphone rufnummer msisdn",
    "health": "diagnosis finding findings illness diagnose diagnoses diagnosen icd icd10 disease krankheit medication medikament medikation allergy allergies allergie blood blutgruppe "
              "symptom symptoms befund therapy therapie treatment behandlung disability behinderung pregnancy schwangerschaft hiv bmi "
              "religion konfession ethnicity ethnie race sexuality orientation gewerkschaft",
    "ip": "ip ipaddress ipaddr ipadresse ipv4 ipv6",
    "address": "street strasse straße str address addresses adresse anschrift hausnummer housenumber hausnr zip zipcode plz postcode postleitzahl "
               "latitude longitude lat lon lng geolocation breitengrad längengrad laengengrad",
    "person": "firstname lastname surname fullname vorname nachname familienname familyname givenname forename middlename maidenname geburtsname nickname username "
              "login loginname person patient employee mitarbeiter mitarbeiterin seller salesperson salesman salesrep verkäufer verkaeufer clerk agent doctor arzt aerztin "
              "teacher lehrer driver fahrer owner inhaber manager assignee assigned recipient empfänger empfaenger sender absender contact ansprechpartner kontakt "
              "kontaktperson sachbearbeiter sachbearbeiterin bearbeiter betreuer kundenname customername passenger passagier guest gast student nurse tenant mieter author autor "
              "beneficiary cardholder reviewer approver technician techniker zuständig zustaendig verantwortlich verantwortlicher responsible supervisor advisor berater consultant cashier kassierer user kunde kürzel kuerzel initials initialen namenszeichen",
}
BY_NAME = {k: set(v.split()) for k, v in BY_NAME.items()}
DOES = set("handled created updated changed modified approved assigned sold entered signed served answered closed opened reviewed checked edited booked "
           "erstellt geändert geaendert bearbeitet genehmigt".split())
SECRET_CODE = set("ssn passport reisepass ausweis ausweisnummer personalausweis steuer steuernummer steuerid taxid vat ust ustid uid plate licence license kennzeichen "
                  "sozialversicherung sozialversicherungsnummer svnr insurance versichertennummer krankenversicherung matrikel matrikelnummer token hash password passwort pin".split())
IDS = set("id ids key keys fk pk sk guid uuid schluessel schlüssel".split())
NUMBERS = set("no nr num number nummer ref reference referenz".split())
CODES = set("code codes sku ean isbn gtin serial seriennummer barcode artikelnummer kundennummer bestellnummer rechnungsnummer auftragsnummer kundennr personalnummer".split())
AMOUNTS = set("amount price total sum cost costs fee tax betrag preis summe gesamt revenue sales salary gehalt lohn income wage balance saldo discount rabatt netto brutto net "
              "gross kosten umsatz shipping goods credit debit limit budget payment value wert money charge margin profit gebühr gebuehr steuerbetrag cent".split())
MEASURES = set("weight kg gewicht gramm height width length depth höhe breite länge size temp temperature temperatur percent prozent rate quote score ratio km cm mm liter litre "
               "hours minutes seconds stunden minuten tage days speed distance factor faktor share anteil bytes kb mb gb ms dauer fläche flaeche qm".split())
COUNTS = set("quantity qty count anzahl menge stock bestand units pieces stueck stück visits clicks opened clicked items persons einwohner punkte points population".split())
ENDS = ("preis", "betrag", "kosten", "umsatz", "gehalt", "summe", "gebühr", "gebuehr", "menge", "anzahl", "gewicht", "dauer", "fläche", "flaeche")
TEXTS = set("note notes comment comments message messages remark remarks bemerkung bemerkungen kommentar kommentare beschreibung description freitext notiz notizen body feedback "
            "reason_text nachricht anmerkung anmerkungen text".split())
TIMES = set("ts time at date epoch timestamp zeit datum created updated".split())
PLACES = set("city town stadt ort country land state bundesland region county district kreis kontinent continent".split())
PEOPLE_TABLES = set("customer customers kunde kunden user users patient patients employee employees mitarbeiter person persons people personen contact contacts member members "
                    "mitglied mitglieder client clients guest guests student students staff personal subscriber subscribers newsletter lead leads driver drivers".split())

# Shares of the different values that look like this; measured in SQL over a part of them.
LOOKS = {
    "mail": r"[^@\s<>]+@[^@\s<>]+\.[^@\s<>]{2,}",
    "phone": r"(\+|00)[0-9][0-9 ()/.\-]{6,18}|\(?0[0-9]{1,5}\)?[ /\-][0-9 /\-]{4,14}|\(?[0-9]{3}\)?[ \-][0-9]{3}[ \-][0-9]{4}",
    "iban": r"[A-Z]{2}[0-9]{2} ?([A-Z0-9]{4} ?){2,7}[A-Z0-9]{1,4}",
    "card": r"[3-6][0-9]{3}([ \-]?[0-9]{4}){2}[ \-]?[0-9]{3,4}",
    "uuid": r"\{?[0-9a-fA-F]{8}-([0-9a-fA-F]{4}-){3}[0-9a-fA-F]{12}\}?",
    "url": r"(https?|ftp)://\S+|www\.\S+",
    "ip": r"([0-9]{1,3}\.){3}[0-9]{1,3}(:[0-9]+)?|([0-9a-fA-F]{1,4}:){3,7}[0-9a-fA-F:]{0,4}",
    "icd": r"[A-TV-Z][0-9]{2}\.[0-9]{1,2}",
    "street": r"[\p{L} .\-']*(stra(ß|ss)e|str\.|weg|gasse|platz|allee|ring|damm|ufer|street| st\.?| road| rd\.?| avenue| ave\.?| lane| drive) ?[0-9]+ ?[a-zA-Z]?|"
              r"[0-9]+[a-z]? [\p{L} .\-']+ (street|st\.?|road|rd\.?|avenue|ave\.?|lane|drive|way|court)",
    "title": r"(Frau|Herr|Herrn|Fr\.|Hr\.|Mr\.?|Mrs\.?|Ms\.?|Miss|Dr\.?|Prof\.?|Mme|Madame|Monsieur|Señora?|Signora?) \p{L}.*",
    "disease": f"(?i).*({DISEASES}).*",
    "digits": r"[0-9]+",
    "coded": r"\S*[0-9]\S*",
    "date": r"[0-9]{4}-[0-9]{2}-[0-9]{2}([ T].*)?|[0-9]{1,2}[./][0-9]{1,2}[./][0-9]{2,4}",
    "name": r"\p{Lu}[\p{L}'’\-]+,? (\p{Lu}\.? |von |van |de |der |den )*\p{Lu}[\p{L}'’\-]+",
}
INSIDE = re.compile(r"[^@\s]+(?:@| ?[(\[](?:at|ät)[)\]] ?| at )[^@\s]+\.[^\W\d_]{2,}\b|[^@\s]+@[^@\s]+\.\w{2,}|\b[A-Z]{2}\d{2}(?: ?[A-Z0-9]{4}){3,}|(?:\+|\b00)\d[\d ()/.\-]{6,}|\b\d(?:[ \-/]?\d){8,}\b|\b(?:\d{1,3}\.){3}\d{1,3}\b")
SURE = re.compile("|".join(f"(?:{LOOKS[k]})" for k in ("mail", "phone", "iban", "card", "ip", "uuid")).replace(r"\p{L}", "[^\\W\\d_]"))
TITLE = re.compile(LOOKS["title"].replace(r"\p{L}", r"[^\W\d_]"))
NAME = re.compile(r"[^\W\d_][^\W\d_]*(?:['’\-][^\W\d_]+)*(?:,? [^\W\d_][^\W\d_]*\.?(?:['’\-][^\W\d_]+)*){1,3}")


def words(name):
    """Words of a column name: customerNo, customer_no and "Customer No" give the same."""
    parts = re.findall(r"[A-ZÄÖÜ]+(?![a-zäöüß])|[A-ZÄÖÜ]?[a-zäöüß]+[0-9]*|[0-9]+", name)
    return [p.lower() for p in parts]


def _hints(name):
    w = words(name)
    joined = {a + b for a, b in zip(w, w[1:])} | {end for x in w for end in ENDS if x.endswith(end)}          # kaufpreis is a preis
    return w, set(w) | joined | {"".join(w)}


def by_name(name):
    """Personal kind that the name alone tells, or None."""
    w, all_ = _hints(name)
    if all_ & IDS or (all_ & NUMBERS and not all_ & (BY_NAME["phone"] | BY_NAME["bank"] | BY_NAME["address"])):
        return None if not all_ & (BY_NAME["iban"] | BY_NAME["mail"]) else ("iban" if "iban" in all_ else "mail")
    for kind, hints in BY_NAME.items():
        if all_ & hints:
            return kind
    if len(w) > 1 and w[-1] in ("by", "von", "durch", "to") and set(w) & DOES:
        return "person"
    return None


def part_of(name, kind, facts):
    _, all_ = _hints(name)
    looks = facts.get("looks") or {}
    if kind == "person":
        if all_ & {"firstname", "vorname", "givenname", "forename", "middlename"}:
            return "first"
        if all_ & {"lastname", "surname", "nachname", "familienname", "familyname", "maidenname", "geburtsname"}:
            return "last"
        if looks.get("name", 0) >= .3:
            return "full"
        if looks.get("first", 0) >= .2 and looks.get("first", 0) >= looks.get("last", 0):
            return "first"
        return "last" if looks.get("last", 0) >= .2 else None if all_ & {"username", "login", "loginname"} else "full"
    if kind == "address":
        if all_ & {"zip", "zipcode", "plz", "postcode", "postleitzahl"}:
            return "zip"
        if all_ & {"latitude", "longitude", "lat", "lon", "lng", "geolocation"}:
            return None
        return "full" if facts.get("words", 0) > 4 else "street"
    return None


def kind_of(name, type, facts):
    """kind, how sure (0 to 1), why.

    facts: filled, distinct, distinct_share, is_key; for texts looks (shares of the different values, see
    LOOKS, and first, last, both), words and length (means); for numbers integer, low, high, decimals,
    same_digits, digits (the median); for dates years (5 %, 50 % and 95 %); table (its name); reads: a text that is a number,
    grouped: written like 1,234,567.
    """
    _, all_ = _hints(name)
    look = facts.get("looks") or {}
    few = _few(facts)
    base = re.sub(r"\(.*", "", type.upper()).strip()
    hint = by_name(name)
    if type.endswith("]") or base in ("STRUCT", "MAP", "UNION", "BLOB", "BIT", "JSON", "GEOMETRY", "INTERVAL", "VARIANT"):
        return "other", 1.0, "type"
    if base == "BOOLEAN":
        return (hint, .8, "name") if hint == "health" else ("flag", 1.0, "type")
    if base.startswith("TIME") and not base.startswith("TIMESTAMP"):
        return "time", 1.0, "type"
    if base == "DATE" or base.startswith("TIMESTAMP"):
        early, middle, late = facts.get("years") or (0, 0, 0)
        if hint == "birth_date":
            return "birth_date", .95, "name"
        if early >= 1900 and middle <= 2000 and late - early >= 30 and facts.get("distinct", 0) > 20:
            return "birth_date", .5, "shape"
        return ("date" if base == "DATE" else "timestamp"), 1.0, "type"
    if base == "UUID":
        return "uuid", 1.0, "type"
    if facts.get("reads") and not all_ & (IDS | NUMBERS | CODES | SECRET_CODE | {"version"}) and hint in (None, "person"):
        return _number(all_, hint, facts, few)
    if "integer" in facts and not facts.get("reads"):
        return _number(all_, hint, facts, few)
    return _text(all_, hint, facts, look, few)


def _few(facts):
    distinct, share = facts.get("distinct", 0), facts.get("distinct_share", 1)
    return distinct <= 200 and share <= .5 or distinct <= 2000 and share <= .01


def _number(all_, hint, facts, few):
    whole, distinct, low, high = facts["integer"], facts.get("distinct", 0), facts.get("low"), facts.get("high")
    if hint and hint not in ("birth_date", "person"):
        return hint, .85, "name"
    if hint == "birth_date":
        return "birth_date", .8, "name"
    if whole and low is not None:
        if distinct == 2 and low == 0 and high == 1:
            return "flag", .8, "shape"
        if all_ & SECRET_CODE and high > 99999:
            return "code", .9, "name"
        dense = facts.get("is_key") and dense_enough(low, high, distinct)
        if facts.get("is_key") and (dense or all_ & (IDS | NUMBERS | CODES)):
            return "key", .95 if all_ & (IDS | NUMBERS | CODES) else .7, "name and shape" if all_ & (IDS | NUMBERS | CODES) else "never repeats"
        if all_ & (IDS | NUMBERS) and facts.get("distinct_share", 0) >= .98 and distinct > 50 and dense_enough(low, high, distinct):
            return "key", .7, "name and shape"            # a key with a few doubles
        if all_ & IDS or hint == "person":
            return "id", .9, "name"
        if all_ & CODES:
            return ("code", .9, "name") if not few else ("category", .7, "few different values")
        if all_ & NUMBERS and (max(abs(low), abs(high)) > 9999 or all_ & PEOPLE_TABLES):
            return "id", .8, "name and shape"
        if not all_ & (AMOUNTS | COUNTS | TIMES | MEASURES) and facts.get("digits", 0) >= 9 and not facts.get("round") and not facts.get("grouped"):
            return "code", .6, "shape"                    # a phone or an account, whatever the column is called
        if not all_ & (AMOUNTS | COUNTS | TIMES) and facts.get("same_digits", 0) >= 6 and distinct > 200:
            return "code", .5, "shape"
        if all_ & COUNTS:
            return "count", .9, "name"
        if not all_ & (AMOUNTS | TIMES | MEASURES) and few and distinct >= 20 and high > 9999 and not facts.get("round"):
            return "code", .5, "shape"                    # few big uneven numbers that repeat: accounts, not measurements
    if all_ & MEASURES:
        return "number", .9, "name"
    if all_ & AMOUNTS or facts.get("decimals") == 2:
        return "amount", .9 if all_ & AMOUNTS else .6, "name" if all_ & AMOUNTS else "shape"
    return "number", .9, "type"


def dense_enough(low, high, distinct):
    return high - low < 2 * max(distinct, 1)


def _text(all_, hint, facts, look, few):
    at_least = lambda k, s: look.get(k, 0) >= s
    for kind in ("mail", "iban", "ip"):
        if at_least(kind, .3) or hint == kind:
            return kind, .95 if at_least(kind, .3) else .7, "name and shape" if hint == kind and at_least(kind, .3) else "shape" if at_least(kind, .3) else "name"
    if at_least("card", .5) or hint == "bank":
        return "bank", .8, "name" if hint == "bank" else "shape"
    if at_least("uuid", .9):
        return "uuid", .95, "shape"
    if at_least("url", .5):
        return "url", .95, "shape"
    if hint == "birth_date":
        return "birth_date", .9, "name"
    if at_least("phone", .5) or hint == "phone":
        return "phone", .9, "name" if hint == "phone" else "shape"
    if hint == "health" or at_least("icd", .5) or at_least("disease", .2):
        return "health", .8, "name" if hint == "health" else "shape"
    if facts.get("words", 0) >= 5 or facts.get("length", 0) > 60:
        return ("address", .7, "name") if hint == "address" else ("text", .9, "long texts")
    if hint == "address" or at_least("street", .3):
        return "address", .9, "name" if hint == "address" else "shape"
    if hint == "person" or at_least("title", .3):
        return "person", .9, "name" if hint == "person" else "shape"
    if all_ & (IDS | NUMBERS | CODES | SECRET_CODE):
        if facts.get("is_key"):
            return "key", .95, "name and shape"
        if all_ & SECRET_CODE:
            return "code", .9, "name"
        if all_ & CODES or not all_ & IDS:
            return ("category", .7, "few different values") if few else ("code", .8, "name") if all_ & CODES else ("id", .8, "name")
        return "id", .9, "name"
    if not all_ & PLACES:
        # first and last name in one value, or a column of only first or only last names
        if at_least("both", .2):
            return "person", .85, "shape"
        enough = .4 if facts.get("distinct", 0) >= 3 else .99
        if at_least("first", enough) or at_least("last", enough):
            return "person", .7, "shape"
        if "name" in all_ | {w[-4:] for w in all_} and (at_least("name", .7) and not at_least("things", .2) or all_ & PEOPLE_TABLES
                                                           or set(words(facts.get("table") or "")) & PEOPLE_TABLES and at_least("name", .3)):
            return "person", .7, "name and shape"
    if at_least("date", .9):
        return "date", .8, "shape"
    if all_ & TEXTS:
        return "text", .9, "name"
    if facts.get("is_key") and at_least("coded", .9):
        return "key", .8, "never repeats"
    if at_least("coded", .9) and facts.get("distinct", 0) >= 20 and not all_ & PLACES:      # P-17 names something, whoever it is
        return "code", .6, "shape"
    if few or all_ & PLACES:
        return "category", .9, "few different values"
    if at_least("coded", .9):
        return "code", .7, "shape"
    return "text", .7, "many different values"


SHORT_NAME = re.compile(r"[^\W\d_][^\W\d_'’\-]{2,}, ?[A-ZÄÖÜ]\.|[A-ZÄÖÜ]\. ?[A-ZÄÖÜ][a-zß-ÿ'’\-]{2,}")                  # Raman, P. and P. Raman
WITH_NAME = re.compile(r"(?:^|\W)(?:Dr|Prof|Frau|Fr|Herrn?|Hr|Mr|Mrs|Ms|Mme|Inh)\.? [A-ZÄÖÜ][\w'’.\-]+|\be\. ?K(?:fr|fm)?\.")      # the firm of one person bears its name
LOGIN = re.compile(r"[a-z]{1,2}[._][^\W\d_]{3,}")


def looks_personal(value):
    """One value that must not be shown whatever its column is called: mail, phone, IBAN, card, name."""
    text = str(value).strip()
    if INSIDE.search(text) or SURE.fullmatch(text) or TITLE.fullmatch(text) or SHORT_NAME.fullmatch(text) or WITH_NAME.search(text):
        return True
    parts = [p.strip(".,").lower() for p in re.split(r"[ ,]+", text)]
    if NAME.fullmatch(text) and len(parts) in (2, 3, 4):
        return any(p in FIRST for p in parts) and not any(p in THINGS for p in parts)
    return False


def could_be_persons(values, name=""):
    """Most values look like names of persons, and few of them name a thing. In doubt yes: the column then shows shares only."""
    texts = [v.strip() for v in values if isinstance(v, str) and v.strip()]
    thing = lambda v: bool(set(re.split(r"[ ,\-]+", v.lower())) & THINGS)
    capital = lambda v: all(p[:1].isupper() for p in v.split())
    names = [v for v in texts if NAME.fullmatch(v) and (capital(v) or v == v.lower() and len(v.split()) == 2)]
    most = lambda some, least: len(some) >= least and len(some) >= .6 * len(values)
    if most(names, 3) and sum(map(thing, names)) < .3 * len(names) or most([v for v in texts if LOGIN.fullmatch(v)], 2):
        return True
    if len(names) == len(values) <= 2 and names and not set(words(name)) & PLACES and all(capital(v) and len(v.split()) > 1 and not thing(v) for v in names):
        return True                                           # only "Priya Raman" and "Olu Brandy": nothing beside them says what they are
    return bool(set(words(name)) & WHO) and most([v for v in texts if re.fullmatch(r"[^\W\d_][^\W\d_'’\-]{2,}", v) and capital(v) and not thing(v)], 2)


def single_names(values):
    """Places of the values that stand out as a name: "Priya Raman" beside web, shop and fair."""
    texts = {i: v.strip() for i, v in enumerate(values) if isinstance(v, str) and v.strip()}
    names = {i for i, v in texts.items() if NAME.fullmatch(v) and all(p[:1].isupper() for p in v.split()) and not set(re.split(r"[ ,\-]+", v.lower())) & THINGS}
    small = [v for i, v in texts.items() if i not in names and v == v.lower()]
    return names if len(small) >= max(2, .6 * (len(texts) - len(names)), len(names)) else set()


def name_words(value):
    """The words of a value that could be a name: "Team Vogt" gives vogt."""
    return [w for w in re.findall(r"[^\W\d_]{3,}", str(value).lower()) if w not in THINGS]
