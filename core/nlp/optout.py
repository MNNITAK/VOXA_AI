"""Does the caller want no more calls? (ARCHITECTURE §6.3)

A phrase list, like :mod:`core.nlp.affirm`: it decides who can never be called
again, so no model's reading of the conversation is trusted with it.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Literal

from core.nlp import affirm

#: What the agent asks before anything is stored for the whole platform, by
#: language. "Yes" must always mean "stop".
QUESTIONS = {
    "hi": "Kya aap chahte hain ki is number par Voxa se dobara call na aaye?",
    "en": "Should we stop all calls to this number?",
    "bn": "এই নম্বরে সব কল কি বন্ধ করে দেব?",
    "gu": "શું આ નંબર પર આવતા બધા કૉલ બંધ કરી દઈએ?",
    "kn": "ಈ ಸಂಖ್ಯೆಗೆ ಬರುವ ಎಲ್ಲಾ ಕರೆಗಳನ್ನು ನಿಲ್ಲಿಸಬೇಕಾ?",
    "ml": "ഈ നമ്പറിലേക്കുള്ള എല്ലാ കോളുകളും നിർത്തണോ?",
    "mr": "या नंबरवर येणारे सगळे कॉल बंद करायचे का?",
    "or": "ଏହି ନମ୍ବରକୁ ଆସୁଥିବା ସମସ୍ତ କଲ ବନ୍ଦ କରିଦେବୁ କି?",
    "pa": "ਕੀ ਇਸ ਨੰਬਰ ਤੇ ਆਉਣ ਵਾਲੀਆਂ ਸਾਰੀਆਂ ਕਾਲਾਂ ਬੰਦ ਕਰ ਦੇਈਏ?",
    "ta": "இந்த எண்ணுக்கு வரும் எல்லா அழைப்புகளையும் நிறுத்த வேண்டுமா?",
    "te": "ఈ నంబరుకు వచ్చే అన్ని కాల్స్ ఆపేయాలా?",
}

#: The same question as a transcript may spell it.
_SPELLINGS = (*QUESTIONS.values(), "क्या आप चाहते हैं कि इस नंबर पर वोक्सा से दोबारा कॉल न आए")
#: Share of the question's words that must have been spoken. A model drops or
#: changes a word; one that was cut off halfway was not asked.
_SPOKEN = 0.8


def question_for(language: str | None) -> str:
    """In the language of the call. Those spoken to in Hindi are asked in Hindi."""
    code = (language or "").lower().split("-")[0]
    if code == "od":  # Sarvam's name for Odia
        code = "or"
    hindi = ("as", "ur", "ne", "kok", "ks", "sd", "sa", "sat", "mni", "brx", "mai", "doi")
    return QUESTIONS.get("hi" if code in hindi else code, QUESTIONS["en"])


# -- requests ----------------------------------------------------------------- #
#
# "Call" and "don't" come in many forms, so a request is put together from parts:
#
#     mujhe CALL   mat kiya karo        NOUN, then a refusal
#     CALL dobara  mat karna            with only words from _BETWEEN in the middle
#     don't ever   CALL me              a refusal, then the noun
#
# Nothing else may stand between the parts: "call cut mat karo" asks to stay on
# the line. A request opens the question and, unless the person then confirms it
# for everybody, stops the workspace that called. "Don't call now, I'm busy"
# matches as well: one workspace fewer is the smaller mistake.

#: What they do not want.
_NOUN = affirm._words(
    "call calls calling phone phones ring kaal fone phon kol calla callu",
    "कॉल कॉल्स काल फोन फ़ोन कॉलें",
    "কল ফোন কলগুলো ফোনকল", "કૉલ કોલ ફોન કૉલ્સ", "ಕಾಲ್ ಕರೆ ಫೋನ್ ಕರೆಗಳು ಕರೆಯನ್ನು", "കോൾ കോള് ഫോൺ ഫോണ്‍ കോളുകൾ",
    "କଲ କଲ୍ ଫୋନ ଫୋନ୍", "ਕਾਲ ਕਾਲਾਂ ਫੋਨ ਫ਼ੋਨ", "கால் போன் ஃபோன் அழைப்பு அழைப்புகள் கால்ஸ்", "కాల్ కాల్స్ ఫోన్",
)
#: May stand between the parts.
_BETWEEN = affirm._words(
    "me us my this number again ever any more anymore please these those such your the to now here from at all on",
    "mujhe mujhko hume humko hamein dobara dubara phir fir phirse se kabhi bhi aage ab abhi yahan par pe is ko roz",
    "baar bar hi aur wapas kripya plz ji aap log parat punha aar abar amake ami fari ennai enakku inimel naaku malli",
    "nanage matte enne eni mainu mainoo",
    "मुझे मुझको हमें दोबारा दुबारा फिर से कभी भी आगे अब अभी यहाँ यहां पर इस नंबर को रोज बार ही और कृपया जी आप",
    "मला आम्हाला परत पुन्हा या नंबरवर",
    "আর আবার আমাকে আমায় এই নম্বরে দয়া করে কখনো কখনও", "ફરી ફરીથી મને હવે આ નંબર પર કૃપા કરીને ક્યારેય",
    "ಮತ್ತೆ ನನಗೆ ಇನ್ನು ಈ ದಯವಿಟ್ಟು", "ഇനി എന്നെ വീണ്ടും ദയവായി", "ଆଉ ମୋତେ ମତେ ପୁଣି ଏହି ଦୟାକରି",
    "ਮੈਨੂੰ ਮੁੜ ਦੁਬਾਰਾ ਫਿਰ ਹੁਣ ਇਸ ਨੰਬਰ ਤੇ ਕਿਰਪਾ ਕਰਕੇ", "இனி இனிமேல் மீண்டும் எனக்கு என்னை தயவுசெய்து",
    "మళ్ళీ మళ్లీ నాకు ఇక ఇకపై దయచేసి",
)
_MAX_BETWEEN = 4
#: After the noun.
_NOT_THAT = affirm._phrases(
    # Hindi and Hinglish
    "mat karo", "mat karna", "mat karein", "mat kare", "mat karen", "mat kijiye", "mat kijiyega", "mat kariye",
    "mat kar", "mat kiya karo", "mat kiya karein", "mat kiya kijiye", "mat karte raho", "mat lagao", "mat lagana",
    "mat do", "mat dena", "mat aana", "nahi karna", "nahin karna", "nahi karo", "nahi karein", "nahi kijiye",
    "nahi kiya karo", "nahi chahiye", "nahin chahiye", "nai chahiye", "nahi aana chahiye", "nahi aani chahiye",
    "na karo", "na karna", "na karein", "na kare", "na karen", "na kijiye", "na kiya karo", "na kiya karein",
    "na aaye", "naa karo", "band karo", "band kar do", "band kar dijiye", "band kijiye", "band karein",
    "karna band karo", "karna band kar do", "karna band kijiye", "karna chhodo", "karna chhod do",
    "मत करो", "मत करना", "मत करें", "मत कीजिए", "मत कीजिये", "मत कीजिएगा", "मत करिए", "मत कर", "मत किया करो",
    "मत किया करें", "मत किया कीजिए", "मत लगाओ", "मत लगाना", "मत देना", "नहीं करना", "नहीं करो", "नहीं करें",
    "नहीं कीजिए", "नहीं किया करो", "नहीं चाहिए", "नही चाहिए", "ना करो", "ना करना", "ना करें", "ना कीजिए", "न करो",
    "न करना", "न करें", "न कीजिए", "न किया करो", "न किया करें", "बंद करो", "बंद कर दो", "बंद कीजिए", "बंद कर दीजिए",
    "बंद करें", "करना बंद करो", "करना बंद कर दो", "करना बंद कीजिए",
    # Marathi
    "karu naka", "karu nakos", "karu nako", "nako", "nakoy", "nakot", "band kara", "karna band kara",
    "करू नका", "करु नका", "करू नकोस", "करु नकोस", "करू नको", "नको", "नकोय", "नकोत", "बंद करा", "करणे बंद करा",
    # Bengali
    "korben na", "korbe na", "korbena", "korbenna", "koro na", "korona", "koris na", "korish na", "korte hobe na",
    "chai na", "lagbe na", "bondho korun", "bondho koro",
    "করবেন না", "করবে না", "করো না", "কোরো না", "করিস না", "করতে হবে না", "চাই না", "লাগবে না", "বন্ধ করুন",
    "বন্ধ করো", "বন্ধ করে দিন", "করা বন্ধ করুন",
    # Gujarati
    "na karso", "na karsho", "na karta", "karso nahi", "karsho nahi", "karta nahi", "nathi joito", "nathi joita",
    "ન કરો", "ના કરો", "ન કરશો", "ના કરશો", "ના કરતા", "કરશો નહીં", "કરશો નહિ", "કરતા નહીં", "નહીં કરતા", "નથી જોઈતા",
    "નથી જોઈતો", "બંધ કરો", "બંધ કરી દો", "કરવાનું બંધ કરો",
    # Punjabi
    "na kareo", "na kario", "na kareyo", "nahi chahida", "nahi chahidi", "band karo ji",
    "ਨਾ ਕਰੋ", "ਨਾ ਕਰਨਾ", "ਨਾ ਕਰਿਓ", "ਨਾ ਕਰੀਂ", "ਨਾ ਕਰਿਆ ਕਰੋ", "ਮਤ ਕਰੋ", "ਨਹੀਂ ਚਾਹੀਦਾ", "ਨਹੀਂ ਚਾਹੀਦੀ", "ਨਹੀਂ ਚਾਹੀਦੀਆਂ",
    "ਬੰਦ ਕਰੋ", "ਬੰਦ ਕਰ ਦਿਓ", "ਕਰਨਾ ਬੰਦ ਕਰੋ",
    # Odia
    "karantu nahi", "karantu nahin", "kara nahi", "kara nahin", "karibe nahi", "karibe nahin", "karanahi",
    "darkar nahi", "banda karantu",
    "କରନ୍ତୁ ନାହିଁ", "କରନ୍ତୁନାହିଁ", "କର ନାହିଁ", "କରନାହିଁ", "କରିବେ ନାହିଁ", "କରିବ ନାହିଁ", "ନ କରନ୍ତୁ", "ନକରନ୍ତୁ", "ଦରକାର ନାହିଁ",
    "ବନ୍ଦ କରନ୍ତୁ", "ବନ୍ଦ କର", "ବନ୍ଦ କରିଦିଅନ୍ତୁ",
    # Tamil
    "pannatheenga", "pannadheenga", "pannathinga", "pannadhinga", "pannatheengal", "pannathey", "pannathe",
    "pannadhe", "pannaadheenga", "pannaatheenga", "panna vendam", "panna vendaam", "panna venam", "pannavendam",
    "pannaatha", "seiyatheenga", "vendam", "vendaam", "venam", "niruthunga",
    "பண்ணாதீங்க", "பண்ணாதீர்கள்", "பண்ணாதே", "பண்ணாத", "பண்ண வேண்டாம்", "பண்ண வேணாம்", "செய்யாதீர்கள்",
    "செய்யாதீங்க", "செய்ய வேண்டாம்", "வேண்டாம்", "வேணாம்", "பண்றத நிறுத்துங்க", "நிறுத்துங்க", "நிறுத்துங்கள்",
    # Telugu
    "cheyakandi", "cheyyakandi", "chey akandi", "cheyoddu", "cheyyoddu", "cheyodhu", "cheyyodhu", "cheyavaddu",
    "cheyyavaddu", "cheyaku", "cheyyaku", "chesyakandi", "vaddu", "voddu", "aapandi",
    "చేయకండి", "చెయ్యకండి", "చేయొద్దు", "చెయ్యొద్దు", "చేయవద్దు", "చెయ్యవద్దు", "చేయకు", "చెయ్యకు", "వద్దు", "ఆపండి",
    "ఆపేయండి", "చేయడం ఆపండి",
    # Kannada
    "madbedi", "maadbedi", "madabedi", "maadabedi", "madbeda", "maadbeda", "madabeda", "maadabeda", "beda",
    "nillisi", "ಮಾಡಬೇಡಿ", "ಮಾಡ್ಬೇಡಿ", "ಮಾಡಬೇಡ", "ಮಾಡ್ಬೇಡ", "ಮಾಡುವುದು ಬೇಡ", "ಬೇಡ", "ನಿಲ್ಲಿಸಿ", "ಮಾಡುವುದನ್ನು ನಿಲ್ಲಿಸಿ",
    # Malayalam
    "cheyyaruthu", "cheyyaruth", "cheyaruthu", "cheyyanda", "cheyyenda", "venda", "nirthu",
    "ചെയ്യരുത്", "ചെയ്യരുതേ", "ചെയ്യണ്ട", "ചെയ്യേണ്ട", "വേണ്ട", "നിർത്തൂ", "നിർത്തണം",
)
#: Before the noun. Not "na": "bolo na, call karo" asks for one.
_NOT_THIS = affirm._phrases(
    "don't", "dont", "do not", "never", "no more",
    "don't want", "dont want", "do not want", "don't want any", "don't want to receive", "dont want to receive",
    "don't want to get", "do not want to receive", "don't need", "dont need", "do not need", "don't give",
    "don't make", "not interested in", "don't like",
    "nahi chahiye", "nahin chahiye", "band karo", "नहीं चाहिए", "नही चाहिए", "बंद करो",
)
#: Whole requests without the parts above.
_WHOLE = affirm._phrases(
    # Not "stop" and then "call": "stop, call me later".
    "stop calling", "stop calls", "stop the calls", "stop these calls", "stop those calls", "stop your calls",
    "stop all calls", "stop all the calls", "stop all these calls", "stop phoning", "stop ringing",
    "stop making calls", "stop making these calls", "quit calling",
    "mat call karo", "mat phone karo", "मत कॉल करो", "मत फोन करो",
    "remove my number", "delete my number", "take me off", "unsubscribe", "stop bothering me", "stop disturbing me",
    "don't bother me", "dont bother me", "don't disturb me", "dont disturb me", "do not disturb me",
    "don't contact me", "dont contact me", "do not contact me", "never contact me", "stop contacting me",
    "stop harassing me", "put me on do not call",
    "number hata do", "number hatao", "number hata dijiye", "number delete karo", "number nikal do",
    "pareshan mat karo", "pareshan mat kijiye", "tang mat karo", "disturb mat karo", "disturb mat kijiye",
    "नंबर हटा दो", "नंबर हटाओ", "नंबर हटा दीजिए", "परेशान मत करो", "परेशान मत कीजिए", "तंग मत करो",
    "डिस्टर्ब मत करो", "डिस्टर्ब मत कीजिए", "त्रास देऊ नका",
    "বিরক্ত করবেন না", "হেরান করো না", "હેરાન ન કરો", "ਤੰਗ ਨਾ ਕਰੋ", "ਪਰੇਸ਼ਾਨ ਨਾ ਕਰੋ",
    "birokto korben na", "heran na karo", "tang na karo",
    "azhaikatheenga", "azhaikadheenga", "azhaikka vendam", "அழைக்காதீங்க", "அழைக்காதீர்கள்", "அழைக்காதே",
    "அழைக்க வேண்டாம்", "கூப்பிடாதீங்க", "கூப்பிட வேண்டாம்", "தொந்தரவு செய்யாதீங்க", "தொந்தரவு பண்ணாதீங்க",
    "kupidatheenga", "koopidatheenga",
    "vilikkaruthu", "vilikkaruth", "vilikkaruthe", "vilikkanda", "vilikkenda", "vilikkandaa",
    "വിളിക്കരുത്", "വിളിക്കരുതേ", "വിളിക്കണ്ട", "വിളിക്കേണ്ട", "വിളിക്കാൻ പാടില്ല",
    "pilavakandi", "పిలవకండి", "ఇబ్బంది పెట్టకండి", "ತೊಂದರೆ ಕೊಡಬೇಡಿ", "ହଇରାଣ କରନ୍ତୁ ନାହିଁ",
)
#: Said in answer to the question, these agree with it.
_AGREES = affirm._phrases(
    "stop", "stop it", "please stop", "stop them", "stop all", "stop all of them",
    "mat karo", "mat karna", "mat kijiye", "mat karein", "dobara mat karna", "band karo", "band kar do",
    "band kar dijiye", "मत करो", "मत करना", "मत कीजिए", "मत करें", "दोबारा मत करना", "बंद करो", "बंद कर दो",
    "बंद कर दीजिए",
    "बंद करा", "বন্ধ করুন", "বন্ধ করে দিন", "বন্ধ করো", "બંધ કરો", "બંધ કરી દો", "ਬੰਦ ਕਰੋ", "ਬੰਦ ਕਰ ਦਿਓ",
    "ବନ୍ଦ କରନ୍ତୁ", "ବନ୍ଦ କରିଦିଅନ୍ତୁ", "நிறுத்துங்க", "நிறுத்துங்கள்", "நிறுத்திடுங்க", "ఆపేయండి", "ఆపండి",
    "ನಿಲ್ಲಿಸಿ", "ನಿಲ್ಲಿಸಿಬಿಡಿ", "നിർത്തൂ", "നിർത്തണം",
)
#: A no that may as well mean "I want no calls".
_UNWANTED = affirm._phrases(
    "nahi chahiye", "nahin chahiye", "nai chahiye", "nahi karna", "don't want", "dont want", "do not want",
    "no more", "नहीं चाहिए", "नही चाहिए", "नको", "চাই না", "નથી જોઈતા", "ਨਹੀਂ ਚਾਹੀਦਾ", "ଦରକାର ନାହିଁ", "வேண்டாம்",
    "வேணாம்", "వద్దు", "ಬೇಡ", "വേണ്ട", "nako", "vendam", "vaddu", "beda", "venda",
)


def _phrase_at(tokens: list[str], at: int, phrases: list[list[str]]) -> int:
    """How long the phrase is that starts here; 0 when there is none."""
    return next((len(p) for p in phrases if tokens[at : at + len(p)] == p), 0)


def _skip(tokens: list[str], at: int) -> range:
    """Where the second part may start, when the first ended before ``at``."""
    last = at
    while last < len(tokens) and last - at < _MAX_BETWEEN and tokens[last] in _BETWEEN:
        last += 1
    return range(at, last + 1)


def _request_at(tokens: list[str], at: int) -> int:
    if whole := _phrase_at(tokens, at, _WHOLE):
        return whole
    if tokens[at] in _NOUN:
        for then in _skip(tokens, at + 1):
            if length := _phrase_at(tokens, then, _NOT_THAT):
                return then + length - at
    # Every one of them, not only the longest: "don't" also begins "don't want".
    for phrase in _NOT_THIS:
        if tokens[at : at + len(phrase)] == phrase:
            for then in _skip(tokens, at + len(phrase)):
                if then < len(tokens) and tokens[then] in _NOUN:
                    return then + 1 - at
    return 0


def _without_requests(tokens: list[str]) -> list[str] | None:
    """``tokens`` without every request to stop, and the small words around it; None when there is none."""
    rest, at, found = [], 0, False
    while at < len(tokens):
        if length := _request_at(tokens, at):
            at, found = at + length, True
        else:
            rest.append(tokens[at])
            at += 1
    return [word for word in rest if word not in _BETWEEN] if found else None


def asks_to_stop(text: str) -> bool:
    return _without_requests(affirm._tokens(text)) is not None


def agrees(reply: str) -> bool:
    """Is this a clear yes to "should we stop all calls to this number?"

    "Haan, band kar do" is one, though :func:`affirm.classify` hears a "stop" in
    it. What is left besides the request must be a yes, or nothing.
    """
    tokens = affirm._tokens(reply)
    if not tokens or "?" in reply or len(tokens) > affirm.MAX_WORDS:
        return False
    rest = _without_requests(tokens)
    if rest is None:
        rest = affirm._take(tokens, _AGREES)
    if rest is None:
        return affirm.classify(reply) is affirm.Answer.YES
    if all(word in affirm._FILLER for word in rest):
        return True
    return affirm.classify(" ".join(rest)) is affirm.Answer.YES


def _refuses(reply: str) -> bool:
    """A no to the question, and nothing in it that could mean "no calls"."""
    tokens = affirm._tokens(reply)
    return (
        affirm.classify(reply) is affirm.Answer.NO
        and _without_requests(tokens) is None
        and affirm._take(tokens, _UNWANTED) is None
        and affirm._take(tokens, _AGREES) is None
    )


def is_question(spoken: str) -> bool:
    """Did the agent ask :data:`QUESTIONS`, and not something like it?"""
    said = set(affirm._tokens(spoken))
    return any(
        len(words & said) >= _SPOKEN * len(words) for words in (set(affirm._tokens(q)) for q in _SPELLINGS)
    )


@dataclass(frozen=True)
class Heard:
    """What a conversation says about calling this person again."""

    #: ``confirmed``: a clear yes to the question. ``unconfirmed``: they asked for
    #: no more calls, or the question got no clear answer. ``refused``: they never
    #: asked, and answered the question with no. ``nothing``: it never came up.
    verdict: Literal["nothing", "refused", "unconfirmed", "confirmed"]
    question: str = ""
    reply: str = ""


def read(turns: Iterable[tuple[str, str]]) -> Heard:
    """Judge a transcript of ``(speaker, text)``: ``agent`` or ``user``.

    Nothing undoes a confirmed request, and no answer takes back one that was
    made: "no" after "call mat karo" may well mean "no calls".
    """
    asked = False
    heard = Heard("nothing")
    question: str | None = None
    replies: list[str] = []
    for speaker, text in turns:
        if speaker == "agent":
            question, replies = (text, []) if is_question(text) else (None, [])
            continue
        if speaker != "user":
            continue
        asked = asked or asks_to_stop(text)
        if question is None:
            if asked and heard.verdict != "unconfirmed":
                heard = Heard("unconfirmed")
            continue
        # Said right after the question; one answer may come in pieces.
        replies.append(text)
        reply = " ".join(replies)
        if agrees(reply):
            return Heard("confirmed", question, reply)
        heard = Heard("refused" if not asked and _refuses(reply) else "unconfirmed", question, reply)
    return heard
