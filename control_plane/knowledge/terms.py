"""The words of a question that a passage has to contain (§11.2 B1).

Callers ask in Hindi, English and both at once, about documents in either. The
commonest words of such questions are listed here under one another, so that
"फीस कितनी है" finds "Tuition fees" without the embedder. Everything else is
matched as it is.
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass

#: Letters, marks (Indian vowel signs are marks) and digits. "12.5", "7:45" and
#: "45,000" are one word: somebody who asks about class 12 does not mean 12.5%.
_WORD = re.compile(r"\d+(?:[.,:]\d+)+|[^\W_]+(?:[\u0300-\u036f\u0900-\u0dff\u200c\u200d]+[^\W_]*)*")

#: Words that say nothing about what is asked.
_EMPTY = frozenset(
    """
    a an the is are was were be been am do does did have has had can could will would shall should may might must
    i me my mine we us our you your yours he she it its they them their this that these those there here
    what which one who whom whose how why whether if then than so and or but not no yes of in on at to for from by
    with about into as any some all also just only very much many more please tell know want need give get let
    when where offer provide available facility there's buy see use work happen per each every other another
    say ask like okay ok hello hi sir madam thanks thank information info details detail question

    hai hain tha thi the ho hoga hogi honge hota hoti hote hua hui kya kaun kaunsa kaunsi kab kahan kaise kitna
    kitni kitne kyun ka ki ke ko se me mein main mai par pe aur ya bhi hi to toh na nahi nahin haan ji jee
    aap aapka aapki aapke mera meri mere mujhe hum humein hamara hamari apna apni apne yeh ye woh wo is us un
    in jo koi kuch kar karna karne karo kare karenge raha rahi rahe sakta sakti sakte chahiye batao bataiye
    batayein bata dijiye dijie liye wala wali wale ek
    kaunse konsa konsi konse kis kiska kiski kiske abhi yahan wahan bhaiya matlab milega milegi milta milti lagega
    lagegi lagta lagti padega padegi dena lena rahega rahegi samajh

    है हैं था थी थे हो होगा होगी होंगे होता होती होते हुआ हुई क्या कौन कौनसा कौनसी कब कहाँ कहां कैसे कितना कितनी
    कितने क्यों का की के को से में मैं पर और या भी ही तो न ना नहीं हाँ हां जी आप आपका आपकी आपके मेरा मेरी मेरे
    मुझे हम हमें हमारा हमारी अपना अपनी अपने यह ये वह वो इस उस इन उन जो कोई कुछ कर करना करने करो करें करेंगे
    रहा रही रहे सकता सकती सकते चाहिए बताओ बताइए बताएं बता दीजिए लिए वाला वाली वाले एक
    कौनसे किस किसका किसकी किसके अभी यहाँ यहां वहाँ वहां भैया मतलब मिलेगा मिलेगी मिलता मिलती लगेगा लगेगी लगता लगती
    पड़ेगा पड़ेगी देना लेना रहेगा रहेगी
    """.split()
)

#: One meaning per line. Each is also matched from its beginning: "fee" finds "fees".
_SAME = [
    line.split()
    for line in """
    fee cost price charge rate tuition amount fees kimat keemat daam shulk paisa kiraya fare rent फीस फ़ीस शुल्क कीमत क़ीमत दाम रेट किराया भाड़ा
    date deadline day tarikh tareekh din तारीख तारीख़ तिथि दिन
    last final close end aakhri akhri antim आखिरी आख़िरी अंतिम
    start begin open shuru khulta khulega khulti शुरू शुरु खुलता खुलती खुलेगा
    time timing hour samay baje समय टाइमिंग टाइम बजे
    admission enrol enroll registration apply dakhila pravesh दाखिला दाखिले दाख़िला प्रवेश एडमिशन
    address location located directions pata पता लोकेशन
    phone contact telephone mobile call फोन फ़ोन संपर्क मोबाइल
    discount offer concession chhoot chhut छूट डिस्काउंट ऑफर
    refund cancellation cancel wapas वापस रिफंड
    holiday vacation chhutti chutti छुट्टी छुट्टियां अवकाश
    class grade standard std kaksha कक्षा क्लास
    document certificate kagaz dastavez दस्तावेज दस्तावेज़ कागज कागज़ प्रमाणपत्र
    bus transport van बस ट्रांसपोर्ट परिवहन
    hostel boarding chhatravas छात्रावास हॉस्टल
    pay payment instalment installment emi kist भुगतान किस्त किश्त
    online ऑनलाइन
    doctor physician डॉक्टर चिकित्सक
    appointment booking book अपॉइंटमेंट बुकिंग
    delivery shipping डिलीवरी
    course program programme कोर्स पाठ्यक्रम
    school vidyalaya स्कूल विद्यालय
    teacher faculty shikshak शिक्षक टीचर
    """.strip().splitlines()
]
#: "Class ten", "10th" and "दसवीं कक्षा" are the same class. The digits come first.
_NUMBERS = [
    [str(n), f"{n}th", *line.split()]
    for n, line in enumerate(
        """
        first 1st pehli pahli पहली पहला
        two second 2nd dusri doosri दूसरी दूसरा
        three third 3rd teesri tisri तीसरी तीसरा
        four fourth chauthi चौथी चौथा
        five fifth paanchvi panchvi पाँचवीं पांचवीं
        six sixth chhathi छठी छठवीं
        seven seventh saatvi satvi सातवीं
        eight eighth aathvi आठवीं
        nine ninth nauvi नौवीं नवीं
        ten tenth dasvi दसवीं
        eleven eleventh gyarahvi ग्यारहवीं
        twelve twelfth barahvi बारहवीं
        """.strip().splitlines(),
        start=1,
    )
]
_GROUP = {word: tuple(group) for group in (*_SAME, *_NUMBERS) for word in group}
#: What is asked rather than what about. Missing from a passage, they prove little.
_TOPICS = frozenset(word for group in _SAME[:5] for word in group)
#: Words for the business itself and for "a year" or "in all". A passage about
#: "school fees" seldom says which school.
_LOOSE = frozenset(
    """
    school vidyalaya स्कूल विद्यालय college कॉलेज coaching कोचिंग institute academy centre center संस्थान अकादमी
    clinic hospital क्लिनिक अस्पताल shop store दुकान office business company your
    annual yearly year monthly month total full saal mahina mahine salana साल महीना महीने वार्षिक मासिक कुल पूरी
    pay payment पेमेंट भुगतान online ऑनलाइन student students child children kid kids morning evening subah shaam सुबह शाम bachche बच्चे छात्र
    """.split()
)

_DIGITS = {ord(d): str(i % 10) for i, d in enumerate("०१२३४५६७८९")}


def _words(text: str) -> list[str]:
    return [w.replace(",", "") for w in _WORD.findall(normal(text))]


def normal(text: str) -> str:
    return unicodedata.normalize("NFC", text).casefold().translate(_DIGITS)


def _stem(word: str) -> str:
    """"fees" and "timings" as "fee" and "timing". ASCII only."""
    if word.isascii() and word.isalpha() and len(word) > 3 and word.endswith("s") and not word.endswith("ss"):
        return word[:-1]
    return word


@dataclass(frozen=True)
class Term:
    #: Any of these will do.
    words: tuple[str, ...]
    generic: bool = False
    #: A fee, a date, a time: "the hostel fee" is a question about the hostel.
    topic: bool = False

    @property
    def number(self) -> bool:
        return self.words[0][0].isdigit()

    @property
    def tsquery(self) -> str:
        """Safe to build: :data:`_WORD` lets no quote or backslash through."""
        return " | ".join(f"'{w}'" if w.isdigit() else f"'{w}':*" for w in self.words)


def terms(question: str) -> list[Term]:
    """The question's terms, each once. At most 16."""
    found: dict[tuple[str, ...], Term] = {}
    for word in _words(question):
        stem = _stem(word)
        if word in _EMPTY or (len(stem) < 2 and not stem.isdigit()):
            continue
        # "10th" and "10वीं" are asked of a passage that says "Class 10".
        if ordinal := re.fullmatch(r"(\d+)(?:st|nd|rd|th|वीं|वी|vi|vin)", stem):
            stem = ordinal.group(1)
        words = _GROUP.get(stem) or _GROUP.get(word) or (stem,)
        topic = words[0] in _TOPICS
        term = Term(words, topic or word in _LOOSE or stem in _LOOSE, topic)
        found.setdefault(term.words, term)
    return list(found.values())[:16]


def key_nouns(asked: list[Term]) -> set[Term]:
    """What a fee, date or time is asked of: the noun next to it, before rather than after."""
    nouns = [t for t in asked if t.topic or not (t.generic or t.number)]
    keys = set()
    for at, term in enumerate(nouns):
        if term.topic:
            keys.update([t for t in (*nouns[:at][-1:], *nouns[at + 1:][:1]) if not t.topic][:1])
    return keys


def judges(term: Term, text: str) -> bool:
    """Whether ``text`` would show the term if it were about it. A Hindi text does
    not say "scholarship"; the words listed above are known in both."""
    return len(term.words) > 1 or any(ch.isascii() == term.words[0].isascii() for ch in text if ch.isalpha())


def holds(term: Term, words: frozenset[str]) -> bool:
    """Whether a passage with these :func:`words_of` has the term."""
    for wanted in term.words:
        if wanted in words:
            return True
        if not wanted[0].isdigit() and len(wanted) > 2 and any(w.startswith(wanted) for w in words):
            return True
    return False


def words_of(text: str) -> frozenset[str]:
    return frozenset(_words(text))
