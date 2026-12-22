"""Billing-address rules for Oceanpayment (pure functions, no Django, no I/O).

Oceanpayment (reply of 2026-12-21): billing country AND state/province are both REQUIRED and
must be ISO 3166 short codes (2 letters); accented characters and non-Latin scripts are NOT
supported. Sanctioned countries / regions must not be sent at all. This module

* transliterates accented Latin text to plain ASCII (NFKD + an explicit table for letters that do
  not decompose: ss, o-slash, ae, oe, d-stroke, l-stroke ...),
* flags whatever is still not printable ASCII afterwards (Chinese, Cyrillic, ...),
* maps country / state NAMES to their codes where that is unambiguous,
* blocks sanctioned countries and sanctioned regions.

Every failure is a BillingError(code, message, fields) with a stable machine ``code`` the
storefront can map. Messages never contain the customer's values.
"""
import re
import unicodedata

UNSUPPORTED_CHARACTERS = 'billing_unsupported_characters'
COUNTRY_INVALID = 'billing_country_invalid'
STATE_UNRESOLVED = 'billing_state_unresolved'
COUNTRY_SANCTIONED = 'billing_country_sanctioned'
REGION_SANCTIONED = 'billing_region_sanctioned'


class BillingError(Exception):
    def __init__(self, code, message, fields=()):
        super().__init__(message)
        self.code, self.message, self.fields = code, message, list(fields)


# ── transliteration ───────────────────────────────────────────────────────────

_EXPLICIT = {
    u'ß': 'ss', u'ẞ': 'SS', u'ø': 'o', u'Ø': 'O', u'æ': 'ae',
    u'Æ': 'AE', u'œ': 'oe', u'Œ': 'OE', u'đ': 'd', u'Đ': 'D',
    u'ð': 'd', u'Ð': 'D', u'þ': 'th', u'Þ': 'TH', u'ł': 'l',
    u'Ł': 'L', u'ı': 'i', u'İ': 'I', u'ħ': 'h', u'Ħ': 'H',
    u'ŧ': 't', u'Ŧ': 'T', u'ŋ': 'n', u'Ŋ': 'N', u'ĸ': 'k',
    u'ſ': 's', u'ĳ': 'ij', u'Ĳ': 'IJ',
    # typographic punctuation / spaces
    u'‘': "'", u'’': "'", u'‚': "'", u'′': "'", u'ʼ': "'",
    u'“': '"', u'”': '"', u'„': '"',
    u'‐': '-', u'‑': '-', u'‒': '-', u'–': '-', u'—': '-',
    u'−': '-',
    u'\u00a0': ' ', u'\u2002': ' ', u'\u2003': ' ', u'\u2009': ' ', u'\u202f': ' ',
    u'\u3000': ' ', u'\u2026': '...',
}


def transliterate(text):
    """Accented Latin -> ASCII. A character with no ASCII form is left as it is, so that
    ``non_ascii`` can reject it."""
    out = []
    for ch in str(text or ''):
        if ch in _EXPLICIT:
            out.append(_EXPLICIT[ch])
        elif ord(ch) < 128:
            out.append(ch)
        else:
            stripped = ''.join(c for c in unicodedata.normalize('NFKD', ch)
                               if not unicodedata.combining(c))
            out.append(stripped if stripped and all(ord(c) < 128 for c in stripped) else ch)
    return ''.join(out)


def non_ascii(text):
    """True when ``text`` still contains anything but printable ASCII."""
    return any(not (32 <= ord(c) < 127) for c in str(text or ''))


def ascii_field(value, field, problems):
    """Transliterate ``value``; append ``field`` to ``problems`` when it is still not ASCII."""
    value = transliterate(value)
    if non_ascii(value):
        problems.append(field)
    return value


# ── countries ─────────────────────────────────────────────────────────────────

SANCTIONED_COUNTRIES = frozenset('IR KP MM CU SY SS SD RU BY VE SO LY YE CD AF'.split())

# Country NAMES (lower case, letters only) -> ISO alpha-2. Not the whole ISO list: the storefront
# sends codes; this lets a typed name work and lets sanctioned countries be recognised by name.
# Unlisted names are refused as "invalid country".
_COUNTRY_NAMES = {
    'unitedstates': 'US', 'unitedstatesofamerica': 'US', 'usa': 'US', 'america': 'US',
    'canada': 'CA', 'mexico': 'MX', 'unitedkingdom': 'GB', 'greatbritain': 'GB',
    'england': 'GB', 'scotland': 'GB', 'wales': 'GB', 'northernireland': 'GB', 'uk': 'GB',
    'australia': 'AU', 'newzealand': 'NZ', 'ireland': 'IE', 'france': 'FR', 'germany': 'DE',
    'spain': 'ES', 'italy': 'IT', 'portugal': 'PT', 'netherlands': 'NL', 'belgium': 'BE',
    'switzerland': 'CH', 'austria': 'AT', 'sweden': 'SE', 'norway': 'NO', 'denmark': 'DK',
    'finland': 'FI', 'poland': 'PL', 'japan': 'JP', 'china': 'CN', 'hongkong': 'HK',
    'taiwan': 'TW', 'singapore': 'SG', 'india': 'IN', 'brazil': 'BR', 'southkorea': 'KR',
    'korea': 'KR', 'republicofkorea': 'KR', 'ukraine': 'UA', 'israel': 'IL',
    'palestine': 'PS', 'stateofpalestine': 'PS', 'kosovo': 'XK', 'kosova': 'XK',
    # sanctioned
    'iran': 'IR', 'islamicrepublicofiran': 'IR',
    'northkorea': 'KP', 'democraticpeoplesrepublicofkorea': 'KP', 'dprk': 'KP',
    'myanmar': 'MM', 'burma': 'MM', 'cuba': 'CU', 'syria': 'SY', 'syrianarabrepublic': 'SY',
    'southsudan': 'SS', 'sudan': 'SD', 'russia': 'RU', 'russianfederation': 'RU',
    'belarus': 'BY', 'venezuela': 'VE', 'somalia': 'SO', 'libya': 'LY', 'yemen': 'YE',
    'democraticrepublicofthecongo': 'CD', 'drcongo': 'CD', 'drc': 'CD', 'congokinshasa': 'CD',
    'afghanistan': 'AF',
}

# Sanctioned regions, matched case-insensitively on word boundaries in the transliterated state /
# city / address text. Grouped by geopolitical region so that city / address matching can be
# scoped to the relevant billing countries (a US street called "Crimea Avenue" is fine), exactly
# like the storefront (oceanPaymentFlow.ts). The STATE field is checked against every name,
# whatever the country.
def _res(*patterns):
    return [re.compile(r'(?<![a-z])(?:%s)(?![a-z])' % p, re.I) for p in patterns]


_UA_REGION_RES = _res(
    r'crimea|crimean|krym|crimee', r'sevastopol', r'donetsk', r'luhansk|lugansk',
    r'zaporizhzhia|zaporizhia|zaporozhye|zaporozhe|zaporizhzhya|zaporijia', r'kherson',
)
# Whole Gaza Strip: separators between words may be a space, a hyphen, several, or nothing.
_GAZA_REGION_RES = _res(
    r'gaza',
    r'khan[\s-]*y(?:o?u|o)n[iu]s|deir[\s-]*(?:al|el)[\s-]*balah|deir[\s-]*albalah|'
    r'dair[\s-]*(?:al|el)[\s-]*balah|rafah|north[\s-]*gaza',
)
_KOSOVO_REGION_RES = _res(r'kosovo|kosova')
_ALL_REGION_RES = _UA_REGION_RES + _GAZA_REGION_RES + _KOSOVO_REGION_RES

_UA_REGION_COUNTRIES = frozenset(('UA', 'RU'))
_GAZA_REGION_COUNTRIES = frozenset(('PS', 'IL'))
_KOSOVO_REGION_COUNTRIES = frozenset(('XK', 'RS'))


def _region_text_hit(text, country, field):
    """True when ``text`` names a sanctioned region. state: all names, any country. city /
    address: Ukrainian regions for UA/RU, Gaza for PS/IL, Kosovo for XK/RS or an unknown country."""
    text = text or ''
    if field == 'state':
        return any(r.search(text) for r in _ALL_REGION_RES)
    if country in _UA_REGION_COUNTRIES and any(r.search(text) for r in _UA_REGION_RES):
        return True
    if country in _GAZA_REGION_COUNTRIES and any(r.search(text) for r in _GAZA_REGION_RES):
        return True
    if (not country or country in _KOSOVO_REGION_COUNTRIES) and \
            any(r.search(text) for r in _KOSOVO_REGION_RES):
        return True
    return False


# ISO 3166-2 subdivision codes of those Ukrainian / Palestinian regions, honoured only when the
# country says so (a bare "14" must not block anybody else).
_REGION_CODES = {
    'UA': {'43', '40', '14', '09', '23', '65',
           'UA-43', 'UA-40', 'UA-14', 'UA-09', 'UA-23', 'UA-65'},
    # Whole Gaza Strip, ISO 3166-2:PS: GZA Gaza, NGZ North Gaza, DEB Deir al-Balah,
    # KYS Khan Yunis, RFH Rafah ("GZ" kept as a legacy / typed shorthand).
    'PS': {'GZA', 'NGZ', 'DEB', 'KYS', 'RFH', 'GZ',
           'PS-GZA', 'PS-NGZ', 'PS-DEB', 'PS-KYS', 'PS-RFH'},
}
_REGION_MESSAGE = ('We are unable to accept payments for billing addresses in this region.')
_COUNTRY_MESSAGE = ('We are unable to accept payments for billing addresses in this country.')


def resolve_country(value):
    """Name or code -> ISO 3166-1 alpha-2 (upper case), or '' when it cannot be resolved.
    "XK" (Kosovo, user-assigned) is returned as such so that it can be blocked."""
    from .countries import ISO_3166_ALPHA2
    text = transliterate(value).strip()
    if re.fullmatch(r'[A-Za-z]{2}', text):
        code = text.upper()
        if code == 'XK' or code in ISO_3166_ALPHA2:
            return code
        return ''
    return _COUNTRY_NAMES.get(re.sub(r'[^a-z]', '', text.lower()), '')


def state_candidates(country, state_raw):
    """Every reading of the state text that a sanctions check must look at: the text itself, the
    parenthesised part ("Something (43)" -> "43"), the text outside it, each with a leading
    country prefix ("UA-43" -> "43") removed, upper-cased, whitespace removed."""
    text = transliterate(state_raw).strip()
    parts = [text] + re.findall(r'\(([^)]*)\)', text) + [re.sub(r'\([^)]*\)', ' ', text)]
    out = set()
    for part in parts:
        key = re.sub(r'[\s_]+', '', part).upper()
        if not key:
            continue
        out.add(key)
        if country and key.startswith(country + '-'):
            out.add(key[len(country) + 1:])
        elif '-' in key:
            out.add(key.split('-', 1)[1])
    return out


def check_sanctions(country, state_raw, texts, state_code=''):
    """Raise BillingError for a sanctioned country, or a sanctioned region named by the state
    (canonicalised first: parenthesised code extracted, country prefix stripped; then checked as
    the canonical code AND as the original text) or by any of ``texts``
    ([(field, transliterated text)]). ``state_code`` is the resolved code, if any."""
    if country in SANCTIONED_COUNTRIES:
        raise BillingError(COUNTRY_SANCTIONED, _COUNTRY_MESSAGE, ['country'])
    if country == 'XK':
        raise BillingError(REGION_SANCTIONED, _REGION_MESSAGE, ['country'])
    blocked = _REGION_CODES.get(country, ())
    candidates = state_candidates(country, state_raw)
    if state_code:
        candidates |= state_candidates(country, state_code)
    if any(c in blocked for c in candidates):
        raise BillingError(REGION_SANCTIONED, _REGION_MESSAGE, ['state'])
    if _region_text_hit(transliterate(state_raw), country, 'state'):
        raise BillingError(REGION_SANCTIONED, _REGION_MESSAGE, ['state'])
    for field, text in texts:
        if _region_text_hit(text, country, 'state' if field == 'state' else 'city'):
            raise BillingError(REGION_SANCTIONED, _REGION_MESSAGE, [field])


# ── states / provinces ────────────────────────────────────────────────────────

US_STATES = {
    'alabama': 'AL', 'alaska': 'AK', 'arizona': 'AZ', 'arkansas': 'AR', 'california': 'CA',
    'colorado': 'CO', 'connecticut': 'CT', 'delaware': 'DE', 'districtofcolumbia': 'DC',
    'washingtondc': 'DC', 'florida': 'FL', 'georgia': 'GA', 'hawaii': 'HI', 'idaho': 'ID',
    'illinois': 'IL', 'indiana': 'IN', 'iowa': 'IA', 'kansas': 'KS', 'kentucky': 'KY',
    'louisiana': 'LA', 'maine': 'ME', 'maryland': 'MD', 'massachusetts': 'MA',
    'michigan': 'MI', 'minnesota': 'MN', 'mississippi': 'MS', 'missouri': 'MO',
    'montana': 'MT', 'nebraska': 'NE', 'nevada': 'NV', 'newhampshire': 'NH',
    'newjersey': 'NJ', 'newmexico': 'NM', 'newyork': 'NY', 'northcarolina': 'NC',
    'northdakota': 'ND', 'ohio': 'OH', 'oklahoma': 'OK', 'oregon': 'OR',
    'pennsylvania': 'PA', 'rhodeisland': 'RI', 'southcarolina': 'SC', 'southdakota': 'SD',
    'tennessee': 'TN', 'texas': 'TX', 'utah': 'UT', 'vermont': 'VT', 'virginia': 'VA',
    'washington': 'WA', 'westvirginia': 'WV', 'wisconsin': 'WI', 'wyoming': 'WY',
    'americansamoa': 'AS', 'guam': 'GU', 'northernmarianaislands': 'MP', 'puertorico': 'PR',
    'virginislands': 'VI', 'usvirginislands': 'VI', 'unitedstatesvirginislands': 'VI',
    'armedforcesamericas': 'AA', 'armedforceseurope': 'AE', 'armedforcespacific': 'AP',
}
CA_PROVINCES = {
    'alberta': 'AB', 'britishcolumbia': 'BC', 'manitoba': 'MB', 'newbrunswick': 'NB',
    'newfoundlandandlabrador': 'NL', 'newfoundland': 'NL', 'northwestterritories': 'NT',
    'novascotia': 'NS', 'nunavut': 'NU', 'ontario': 'ON', 'princeedwardisland': 'PE',
    'quebec': 'QC', 'saskatchewan': 'SK', 'yukon': 'YT', 'yukonterritory': 'YT',
}
AU_STATES = {
    'newsouthwales': 'NSW', 'victoria': 'VIC', 'queensland': 'QLD', 'westernaustralia': 'WA',
    'southaustralia': 'SA', 'tasmania': 'TAS', 'australiancapitalterritory': 'ACT',
    'northernterritory': 'NT',
}
_STATE_TABLES = {'US': US_STATES, 'CA': CA_PROVINCES, 'AU': AU_STATES}  # AU: 3-letter, see resolve_state
_STATE_CODES = {c: set(t.values()) for c, t in _STATE_TABLES.items()}


def resolve_state(country, value):
    """State / province -> the 2-letter code SENT to Oceanpayment, or '' when that is not possible.

    Oceanpayment requires exactly two ASCII letters for every country.
    US / CA: a code valid for that country (any case) or its full name (also "Name (XX)").
    Other countries: after extracting a parenthesised code ("Name (XX)") if there is one, the
    value must be exactly two ASCII letters (upper-cased); anything else (1 or 3 characters,
    digits, names) is refused rather than guessed.
    AU is the one exception: its ISO 3166-2 codes (NSW, VIC, QLD ...) have three letters and are
    kept as they are (NOT invented 2-letter forms). Whether Oceanpayment accepts them is an open
    question for Oceanpayment; see the report / docs."""
    text = transliterate(value).strip()
    if not text:
        return ''
    labelled = re.fullmatch(r'(.*?)\s*\(\s*([A-Za-z0-9]{1,3})\s*\)', text)
    if labelled:
        if country in _STATE_TABLES:
            return resolve_state(country, labelled.group(2)) or (
                resolve_state(country, labelled.group(1)) if labelled.group(1) else '')
        text = labelled.group(2)          # the code in brackets is the value
    elif '(' in text or ')' in text:
        return ''
    table = _STATE_TABLES.get(country)
    if table is not None:
        code = text.upper().replace('.', '')
        if code in _STATE_CODES[country]:
            return code
        return table.get(re.sub(r'[^a-z]', '', text.lower()), '')
    return text.upper() if re.fullmatch(r'[A-Za-z]{2}', text) else ''
