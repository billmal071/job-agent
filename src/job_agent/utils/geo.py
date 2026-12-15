"""Conservative location -> country resolution.

``resolve_location`` returns, for every comma/slash/dash separated part of a
location string that can be recognised, the *candidate* countries of that part
(a list, because "CA" may be California or Canada, "Georgia" the US state or
the country). Callers only act when NO candidate of ANY recognised part is the
profile's country, so ambiguity never causes a false skip. Unrecognised text
resolves to nothing.
"""

from __future__ import annotations

import re
import unicodedata

# ISO 3166-1 alpha-2 -> common country name.
_ISO = (
    "AF:Afghanistan,AL:Albania,DZ:Algeria,AD:Andorra,AO:Angola,AR:Argentina,"
    "AM:Armenia,AU:Australia,AT:Austria,AZ:Azerbaijan,BS:Bahamas,BH:Bahrain,"
    "BD:Bangladesh,BB:Barbados,BY:Belarus,BE:Belgium,BZ:Belize,BJ:Benin,"
    "BT:Bhutan,BO:Bolivia,BA:Bosnia and Herzegovina,BW:Botswana,BR:Brazil,"
    "BN:Brunei,BG:Bulgaria,BF:Burkina Faso,BI:Burundi,KH:Cambodia,CM:Cameroon,"
    "CA:Canada,CV:Cape Verde,CF:Central African Republic,TD:Chad,CL:Chile,"
    "CN:China,CO:Colombia,CG:Congo,CD:DR Congo,CR:Costa Rica,CI:Ivory Coast,"
    "HR:Croatia,CU:Cuba,CY:Cyprus,CZ:Czech Republic,DK:Denmark,DJ:Djibouti,"
    "DO:Dominican Republic,EC:Ecuador,EG:Egypt,SV:El Salvador,GQ:Equatorial Guinea,"
    "ER:Eritrea,EE:Estonia,SZ:Eswatini,ET:Ethiopia,FJ:Fiji,FI:Finland,FR:France,"
    "GA:Gabon,GM:Gambia,GE:Georgia,DE:Germany,GH:Ghana,GR:Greece,GT:Guatemala,"
    "GN:Guinea,GY:Guyana,HT:Haiti,HN:Honduras,HK:Hong Kong,HU:Hungary,IS:Iceland,"
    "IN:India,ID:Indonesia,IR:Iran,IQ:Iraq,IE:Ireland,IL:Israel,IT:Italy,"
    "JM:Jamaica,JP:Japan,JO:Jordan,KZ:Kazakhstan,KE:Kenya,KW:Kuwait,KG:Kyrgyzstan,"
    "LA:Laos,LV:Latvia,LB:Lebanon,LS:Lesotho,LR:Liberia,LY:Libya,LT:Lithuania,"
    "LU:Luxembourg,MO:Macau,MG:Madagascar,MW:Malawi,MY:Malaysia,MV:Maldives,"
    "ML:Mali,MT:Malta,MR:Mauritania,MU:Mauritius,MX:Mexico,MD:Moldova,MN:Mongolia,"
    "ME:Montenegro,MA:Morocco,MZ:Mozambique,MM:Myanmar,NA:Namibia,NP:Nepal,"
    "NL:Netherlands,NZ:New Zealand,NI:Nicaragua,NE:Niger,NG:Nigeria,"
    "MK:North Macedonia,NO:Norway,OM:Oman,PK:Pakistan,PS:Palestine,PA:Panama,"
    "PG:Papua New Guinea,PY:Paraguay,PE:Peru,PH:Philippines,PL:Poland,PT:Portugal,"
    "PR:Puerto Rico,QA:Qatar,RO:Romania,RU:Russia,RW:Rwanda,SA:Saudi Arabia,"
    "SN:Senegal,RS:Serbia,SL:Sierra Leone,SG:Singapore,SK:Slovakia,SI:Slovenia,"
    "SO:Somalia,ZA:South Africa,KR:South Korea,SS:South Sudan,ES:Spain,"
    "LK:Sri Lanka,SD:Sudan,SR:Suriname,SE:Sweden,CH:Switzerland,SY:Syria,"
    "TW:Taiwan,TJ:Tajikistan,TZ:Tanzania,TH:Thailand,TG:Togo,TT:Trinidad and Tobago,"
    "TN:Tunisia,TR:Turkey,TM:Turkmenistan,UG:Uganda,UA:Ukraine,"
    "AE:United Arab Emirates,GB:United Kingdom,US:United States,UY:Uruguay,"
    "UZ:Uzbekistan,VE:Venezuela,VN:Vietnam,YE:Yemen,ZM:Zambia,ZW:Zimbabwe"
)
ISO_CODES: dict[str, str] = dict(p.split(":") for p in _ISO.split(","))

_ALIASES = {
    "usa": "United States",
    "u.s.a.": "United States",
    "u.s.": "United States",
    "us": "United States",
    "united states of america": "United States",
    "america": "United States",
    "uk": "United Kingdom",
    "u.k.": "United Kingdom",
    "great britain": "United Kingdom",
    "britain": "United Kingdom",
    "england": "United Kingdom",
    "scotland": "United Kingdom",
    "wales": "United Kingdom",
    "northern ireland": "United Kingdom",
    "uae": "United Arab Emirates",
    "emirates": "United Arab Emirates",
    "czechia": "Czech Republic",
    "viet nam": "Vietnam",
    "korea": "South Korea",
    "republic of korea": "South Korea",
    "russian federation": "Russia",
    "turkiye": "Turkey",
    "holland": "Netherlands",
    "the netherlands": "Netherlands",
    "cote d'ivoire": "Ivory Coast",
    "drc": "DR Congo",
    "democratic republic of the congo": "DR Congo",
    "democratic republic of congo": "DR Congo",
    "republic of the congo": "Congo",
    "macao": "Macau",
    "burma": "Myanmar",
    "swaziland": "Eswatini",
    "cabo verde": "Cape Verde",
    "palestinian territories": "Palestine",
    "federal republic of nigeria": "Nigeria",
    "fct": "Nigeria",
    "federal capital territory": "Nigeria",
}

# alias (lowercase, ascii) -> canonical country; ISO names resolve to themselves.
_COUNTRY_BY_NAME: dict[str, str] = {n.lower(): n for n in ISO_CODES.values()}
_COUNTRY_BY_NAME.update(_ALIASES)

_US_STATES = (
    "alabama,alaska,arizona,arkansas,california,colorado,connecticut,delaware,"
    "florida,georgia,hawaii,idaho,illinois,indiana,iowa,kansas,kentucky,"
    "louisiana,maine,maryland,massachusetts,michigan,minnesota,mississippi,"
    "missouri,montana,nebraska,nevada,new hampshire,new jersey,new mexico,"
    "new york,north carolina,north dakota,ohio,oklahoma,oregon,pennsylvania,"
    "rhode island,south carolina,south dakota,tennessee,texas,utah,vermont,"
    "virginia,washington,west virginia,wisconsin,wyoming,district of columbia,"
    "washington dc,washington d.c."
).split(",")
_US_CODES = (
    "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA ME MD MA MI MN MS MO "
    "MT NE NV NH NJ NM NY NC ND OH OK OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC"
).split()
_CA_PROVINCES = (
    "ontario,quebec,british columbia,alberta,manitoba,saskatchewan,nova scotia,"
    "new brunswick,newfoundland,newfoundland and labrador,prince edward island"
).split(",")
_CA_CODES = "ON QC BC AB MB SK NS NB NL PE NT YT NU".split()

# Major cities (unambiguous enough that the bare name identifies the country).
_CITIES_RAW = {
    "Nigeria": "lagos,abuja,ibadan,port harcourt,kano,kaduna,enugu,benin city,"
    "owerri,lekki,ikeja,victoria island,yaba,abeokuta,warri,jos,ilorin,calabar,"
    "uyo,akure",
    "Egypt": "cairo,giza,alexandria,luxor,aswan,new cairo,sharm el sheikh,hurghada",
    "Pakistan": "islamabad,karachi,lahore,rawalpindi,faisalabad,peshawar,multan",
    "Vietnam": "hanoi,ho chi minh city,saigon,da nang,haiphong",
    "India": "bangalore,bengaluru,mumbai,delhi,new delhi,hyderabad,chennai,pune,"
    "kolkata,noida,gurgaon,gurugram,ahmedabad,jaipur,kochi,coimbatore",
    "Bangladesh": "dhaka,chittagong",
    "Sri Lanka": "colombo",
    "Philippines": "manila,makati,cebu,quezon city,taguig",
    "Indonesia": "jakarta,bali,surabaya,bandung",
    "Malaysia": "kuala lumpur,penang,johor bahru",
    "Thailand": "bangkok,chiang mai,phuket",
    "Hong Kong": "hong kong",
    "China": "beijing,shanghai,shenzhen,guangzhou,hangzhou,chengdu",
    "Japan": "tokyo,osaka,kyoto,yokohama,nagoya",
    "South Korea": "seoul,busan",
    "Taiwan": "taipei",
    "Australia": "sydney,melbourne,brisbane,perth,adelaide,canberra",
    "New Zealand": "auckland,wellington,christchurch",
    "United Kingdom": "london,manchester,edinburgh,glasgow,leeds,bristol,liverpool,"
    "belfast,cardiff,sheffield,nottingham,oxford,newcastle upon tyne",
    "Ireland": "dublin,cork,galway",
    "Germany": "berlin,munich,munchen,hamburg,frankfurt,cologne,koln,stuttgart,"
    "dusseldorf,leipzig,dresden,nuremberg",
    "France": "paris,lyon,marseille,toulouse,nantes,bordeaux,lille,nice",
    "Spain": "madrid,barcelona,valencia,seville,malaga,bilbao",
    "Portugal": "lisbon,porto",
    "Italy": "rome,milan,turin,naples,bologna,florence",
    "Netherlands": "amsterdam,rotterdam,the hague,utrecht,eindhoven",
    "Belgium": "brussels,antwerp,ghent",
    "Switzerland": "zurich,geneva,basel,lausanne",
    "Austria": "vienna,graz",
    "Sweden": "stockholm,gothenburg,malmo",
    "Norway": "oslo,bergen",
    "Denmark": "copenhagen,aarhus",
    "Finland": "helsinki,espoo,tampere",
    "Poland": "warsaw,krakow,wroclaw,gdansk,poznan",
    "Czech Republic": "prague,brno",
    "Hungary": "budapest",
    "Romania": "bucharest,cluj-napoca,cluj",
    "Bulgaria": "sofia",
    "Greece": "athens,thessaloniki",
    "Ukraine": "kyiv,kiev,lviv,kharkiv",
    "Russia": "moscow,saint petersburg,st. petersburg",
    "Turkey": "istanbul,ankara,izmir",
    "Georgia": "tbilisi",
    "Israel": "tel aviv,jerusalem,haifa",
    "United Arab Emirates": "dubai,abu dhabi,sharjah",
    "Saudi Arabia": "riyadh,jeddah",
    "Qatar": "doha",
    "Jordan": "amman",
    "Lebanon": "beirut",
    "Morocco": "casablanca,rabat,marrakech",
    "Tunisia": "tunis",
    "Algeria": "algiers",
    "Kenya": "nairobi,mombasa",
    "Ghana": "accra,kumasi",
    "South Africa": "johannesburg,cape town,pretoria,durban",
    "Ethiopia": "addis ababa",
    "Uganda": "kampala",
    "Tanzania": "dar es salaam",
    "Rwanda": "kigali",
    "Senegal": "dakar",
    "Canada": "toronto,vancouver,montreal,ottawa,calgary,edmonton,winnipeg,waterloo",
    "Mexico": "mexico city,guadalajara,monterrey",
    "Brazil": "sao paulo,rio de janeiro,brasilia,belo horizonte",
    "Argentina": "buenos aires",
    "Colombia": "bogota,medellin",
    "Peru": "lima",
    "United States": "new york city,nyc,san francisco,los angeles,san diego,"
    "seattle,boston,chicago,houston,dallas,austin,atlanta,miami,denver,"
    "philadelphia,phoenix,las vegas,portland,san jose,silicon valley,"
    "bay area,san francisco bay,mountain view,palo alto,sunnyvale,menlo park,cupertino,"
    "redmond,bellevue,pittsburgh,detroit,minneapolis,salt lake city,provo,"
    "mclean,reston,orlando,tampa,charlotte,raleigh,nashville,"
    "brooklyn,santa clara,irvine,oakland,boulder,columbus,"
    "indianapolis,kansas city,st. louis,baltimore,san antonio",
}
_CITIES: dict[str, str] = {
    c: country for country, names in _CITIES_RAW.items() for c in names.split(",")
}

_SPLIT_RE = re.compile(
    r"\s*(?:[,;|/\n()\[\]]|\s[-–—]\s|\s+or\s+|\s+&\s+)\s*", re.IGNORECASE
)
_LEAD_RE = re.compile(
    r"^(?:fully\s+)?(?:remote|hybrid|on[\s-]?site|in[\s-]?office)"
    r"(?:\s+(?:work|role|position|job))?\s*(?:in|within|from|based\s+in|:)?\s+",
    re.IGNORECASE,
)
_LEAD_FILLER_RE = re.compile(r"^(?:greater|in|within|based in|the)\s+", re.IGNORECASE)
_TRAIL_RE = re.compile(
    r"\s+(?:area|metropolitan|capital|metro area|metro|region|province|state|county|"
    r"district|city|remote|hybrid|on[\s-]?site)$",
    re.IGNORECASE,
)
_AREA_NOTE_RE = re.compile(r"\([^()]*\barea\)", re.IGNORECASE)
_WORD_ONLY_RE = re.compile(
    r"^(?:remote|hybrid|on[\s-]?site|in[\s-]?office|anywhere|worldwide|global|"
    r"work from home|wfh|hybrid work)$",
    re.IGNORECASE,
)


def _fold(text: str) -> str:
    return unicodedata.normalize("NFKD", text or "").encode("ascii", "ignore").decode()


def canonical_country(name: str) -> str | None:
    """Canonical country for a name/alias/ISO code ("Nigeria", "NG"), else None."""
    n = _fold(name).strip()
    if not n:
        return None
    low = n.lower()
    if low in _COUNTRY_BY_NAME:
        return _COUNTRY_BY_NAME[low]
    if len(n) == 2 and n.upper() in ISO_CODES:
        return ISO_CODES[n.upper()]
    return None


def _part_candidates(raw: str, *, last: bool) -> list[str]:
    """Candidate countries for one location part ([] = not recognised)."""
    part = _fold(raw).strip().strip(".").strip()
    part = re.sub(r"\b\d{3,}(?:-\d+)?\b", "", part).strip()  # zip / postcodes
    if not part or _WORD_ONLY_RE.match(part):
        return []
    for _ in range(2):
        part = _LEAD_RE.sub("", part).strip()
        part = _LEAD_FILLER_RE.sub("", part).strip()
    while " " in part:
        trimmed = _TRAIL_RE.sub("", part).strip()
        if trimmed == part:
            break
        part = trimmed
    if not part or _WORD_ONLY_RE.match(part):
        return []
    low = part.lower()
    out: list[str] = []
    # Two-letter codes: only as the last part (or alone), upper-case.
    if len(part) == 2 and part.isupper():
        if not last:
            return []
        if part in _US_CODES:
            out.append("United States")
        if part in _CA_CODES:
            out.append("Canada")
        if part in ISO_CODES:
            out.append(ISO_CODES[part])
        return list(dict.fromkeys(out))
    if low in _US_STATES:
        out.append("United States")
    if low in _CA_PROVINCES:
        out.append("Canada")
    if low in _COUNTRY_BY_NAME:
        out.append(_COUNTRY_BY_NAME[low])
    if not out and low in _CITIES:
        out.append(_CITIES[low])
    return list(dict.fromkeys(out))


def resolve_location(location: str) -> list[list[str]]:
    """Candidate countries per recognised part of ``location`` (may be empty)."""
    location = _AREA_NOTE_RE.sub("", location or "")  # "(Downtown area)"
    parts = [p for p in _SPLIT_RE.split(location) if p and p.strip()]
    out: list[list[str]] = []
    for i, p in enumerate(parts):
        cands = _part_candidates(p, last=i == len(parts) - 1)
        if cands:
            out.append(cands)
    return out
