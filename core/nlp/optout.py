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
# the line. Asking to be taken off a list is a request too (:func:`_off_the_list`).
#
# A request is ``clear``, or one of two that only open the question, because they
# may mean less than "never again":
#
#     later   "don't call me before 5": a time is named
#     aside   "don't call my office", "I don't want your phone"
#
# A clear one stops the workspace that called, whatever is said afterwards. The
# others stop it unless the person, when asked, says no or says when to call.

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
    "karna band karo", "karna band kar do", "karna band kar dijiye", "karna band kijiye", "karna chhodo",
    *(f"{why} {do} band karo" for why in ("kyu", "kyun", "kyon") for do in ("karte ho", "karte hain", "kar rahe ho")), "karna chhod do",
    "करना बंद कर दीजिए", "करना छोड़ दो",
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
    "na karso", "na karsho", "na karta", "ન કરતા", "ન કરતાં", "karso nahi", "karsho nahi", "karta nahi", "nathi joito", "nathi joita",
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
    *(f"{no} {write} or" for no in ("don't", "dont", "do not") for write in ("message", "text", "sms", "whatsapp", "email")),
    "don't want", "dont want", "do not want", "don't want any", "don't want to receive", "dont want to receive",
    "don't want to get", "do not want to receive", "don't need", "dont need", "do not need", "don't give",
    "don't make", "not interested in", "don't like",
    "nahi chahiye", "nahin chahiye", "band karo", "नहीं चाहिए", "नही चाहिए", "बंद करो",
)
#: Whole requests without the parts above.
_WHOLE = affirm._phrases(
    # One new example a line is enough, here and in tests/optout_phrases.txt.
    "opt out",
    "opt me out",
    "lose my number",
    # Not "stop" and then "call": "stop, call me later".
    "stop calling", "stop calls", "stop the calls", "stop these calls", "stop those calls", "stop your calls",
    "stop all calls", "stop all the calls", "stop all these calls", "stop phoning", "stop ringing",
    "stop making calls", "stop making these calls", "quit calling",
    "mat call karo", "mat phone karo", "मत कॉल करो", "मत फोन करो",
    "remove my number", "delete my number", "block my number", "unsubscribe", "stop spamming me", "stop bothering me", "stop disturbing me",
    "don't bother me", "dont bother me", "don't disturb me", "dont disturb me", "do not disturb me",
    "don't contact me", "dont contact me", "do not contact me", "never contact me", "stop contacting me",
    "stop harassing me", "put me on do not call",
    *(
        f"{no} {wish} to be {called}" for no in ("don't", "dont", "do not")
        for wish in ("wish", "want", "like") for called in ("called", "contacted", "disturbed")
    ),
    *(f"{again} {call} kiya to" for again in ("dobara", "dubara", "phir se") for call in ("call", "phone")),
    "दोबारा कॉल किया तो", "दोबारा फोन किया तो",
    "pareshan mat karo", "pareshan mat kijiye", "tang mat karo", "disturb mat karo", "disturb mat kijiye",
    "परेशान मत करो", "परेशान मत कीजिए", "तंग मत करो",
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
    "never", "kabhi nahi", "kabhi nahin", "kabhi bhi nahi", "kabhi bhi nahin", "कभी नहीं", "कभी भी नहीं", "कधीच नाही",
    "kokhono na", "কখনো না", "কখনও না", "ક્યારેય નહીં", "ક્યારેય નહિ", "kyarey nahi", "ਕਦੇ ਨਹੀਂ", "kade nahi", "କେବେ ନାହିଁ",
    "ஒருபோதும்", "எப்பவும் வேண்டாம்", "ఎప్పుడూ వద్దు", "ಯಾವತ್ತೂ ಬೇಡ", "ഒരിക്കലും",
    "no more", "नहीं चाहिए", "नही चाहिए", "नको", "চাই না", "નથી જોઈતા", "ਨਹੀਂ ਚਾਹੀਦਾ", "ଦରକାର ନାହିଁ", "வேண்டாம்",
    "வேணாம்", "వద్దు", "ಬೇಡ", "വേണ്ട", "nako", "vendam", "vaddu", "beda", "venda",
)

#: "No, never mind" is only a no.
_NEVER_BUT = affirm._phrases("never mind", "never stop", "don't stop", "dont stop", "do not stop", "never said", "never asked")

#: Also a telephone: "phone nahi chahiye" turns down a phone, not a call.
_DEVICE = affirm._words(
    "phone phones fone phon", "फोन फ़ोन ফোন ફોન ಫೋನ್ ഫോൺ ഫോണ്‍ ଫୋନ ଫୋନ୍ ਫੋਨ ਫ਼ੋਨ போன் ஃபோன் ఫోన్",
)
#: "Don't want", "don't need", "switch off": what is said of a thing, too.
_OF_A_THING = affirm._phrases(
    "nahi chahiye", "nahin chahiye", "nai chahiye", "band karo", "band kar do", "band kar dijiye", "band kijiye",
    "band karein", "नहीं चाहिए", "नही चाहिए", "बंद करो", "बंद कर दो", "बंद कीजिए", "बंद कर दीजिए", "बंद करें",
    "nako", "nakoy", "nakot", "band kara", "नको", "नकोय", "नकोत", "बंद करा",
    "chai na", "lagbe na", "bondho korun", "bondho koro", "চাই না", "লাগবে না", "বন্ধ করুন", "বন্ধ করো", "বন্ধ করে দিন",
    "nathi joito", "nathi joita", "નથી જોઈતા", "નથી જોઈતો", "બંધ કરો", "બંધ કરી દો",
    "nahi chahida", "nahi chahidi", "ਨਹੀਂ ਚਾਹੀਦਾ", "ਨਹੀਂ ਚਾਹੀਦੀ", "ਨਹੀਂ ਚਾਹੀਦੀਆਂ", "ਬੰਦ ਕਰੋ", "ਬੰਦ ਕਰ ਦਿਓ",
    "darkar nahi", "banda karantu", "ଦରକାର ନାହିଁ", "ବନ୍ଦ କରନ୍ତୁ", "ବନ୍ଦ କର", "ବନ୍ଦ କରିଦିଅନ୍ତୁ",
    "vendam", "vendaam", "venam", "வேண்டாம்", "வேணாம்", "vaddu", "voddu", "వద్దు", "beda", "ಬೇಡ", "venda", "വേണ്ട",
    "don't want", "dont want", "do not want", "don't want any", "don't need", "dont need", "do not need", "don't like",
    "no more",
)
#: "I don't want your phone": theirs, so it may be the calls.
_YOURS = affirm._words("your aapka aapke aapki tumhara tumhare आपका आपके आपकी तुमचा तुमचे আপনার તમારો તમારા ਤੁਹਾਡਾ ਤੁਹਾਡੇ")

#: Next to a request, these make it one for a time.
_WHEN = affirm._words(
    "now before after until till while when today tonight tomorrow morning afternoon evening night noon weekend",
    "weekends sunday monday tuesday wednesday thursday friday saturday am pm o'clock moment busy early late",
    "abhi aaj kal parso parson subah dopahar shaam sham raat baje pehle itni",
    "अभी आज कल परसों सुबह दोपहर शाम रात बजे पहले आत्ता आता उद्या सकाळी दुपारी संध्याकाळी रात्री आधी atta udya sakali",
    "এখন আজ আজকে কাল কালকে সকালে দুপুরে বিকেলে রাতে আগে ekhon aaj ajke kalke sokale dupure bikele rate",
    "હમણાં અત્યારે આજે કાલે સવારે બપોરે સાંજે રાત્રે પહેલાં hamna atyare aaje kale savare bapore sanje",
    "ਹੁਣੇ ਅੱਜ ਕੱਲ੍ਹ ਸਵੇਰੇ ਦੁਪਹਿਰੇ ਸ਼ਾਮ ਰਾਤ ਪਹਿਲਾਂ hune ajj savere", "ଏବେ ଆଜି କାଲି ସକାଳେ ସନ୍ଧ୍ୟାରେ ରାତିରେ ebe aji",
    "இப்போ இப்போது இப்ப இன்னைக்கு இன்று நாளைக்கு நாளை காலையில மாலையில ராத்திரி முன்னாடி ippo ippa innaiku naalaiku kaalaila",
    "ఇప్పుడు ఈరోజు రేపు ఉదయం మధ్యాహ్నం సాయంత్రం రాత్రి ముందు ippudu eeroju repu udayam sayantram",
    "ಈಗ ಇವತ್ತು ನಾಳೆ ಬೆಳಿಗ್ಗೆ ಮಧ್ಯಾಹ್ನ ಸಂಜೆ ರಾತ್ರಿ ಮೊದಲು iga eega ivattu naale beligge sanje",
    "ഇപ്പോൾ ഇപ്പോ ഇന്ന് നാളെ രാവിലെ ഉച്ചയ്ക്ക് വൈകിട്ട് രാത്രി മുമ്പ് ippol ippo innu naale ravile vaikittu",
)
#: They take that back: it is meant for good.
_FOR_GOOD = affirm._words(
    "again anymore ever forever every daily roz रोज kabhi dobara dubara phirse hamesha कभी दोबारा दुबारा हमेशा पुन्हा कधीच parat punha",
    "আবার কখনো কখনও abar ফির ફરી ફરીથી ક્યારેય fari ਦੁਬਾਰਾ ਕਦੇ kade ପୁଣି କେବେ இனி இனிமேல் மீண்டும் ini inime inimel",
    "మళ్ళీ మళ్లీ ఇకపై ఎప్పుడూ malli ಮತ್ತೆ ಇನ್ನು matte innu ഇനി വീണ്ടും ഒരിക്കലും eni inni",
)
_FOR_GOOD_PHRASES = affirm._phrases(
    "any more", "from now on", "after today", "after this", "at any time", "aaj ke baad", "aaj se", "ab se",
    "abhi se", "आज के बाद", "आज से", "अब से", "अभी से", "আজ থেকে", "আজকের পর", "આજ પછી", "ਅੱਜ ਤੋਂ", "आजपासून",
)
#: May stand between a request and its time.
_AROUND = _BETWEEN | affirm._words(
    "in on for so just right if im i'm i am this ko mein me ke ki tak baad ek do teen को में के तक बाद",
)
_NEAR = 5
#: Not my number, but another: "office ke number pe call mat karo".
_PLACES = affirm._words(
    "office work home ghar dukaan dukan shop landline wife husband mother father ऑफिस ऑफ़िस घर दुकान",
)
_TITLES = affirm._words("sir madam maam ma'am bhaiya bhai uncle aunty beta सर मैडम भैया अंकल आंटी")

# -- "take my number off your list" -------------------------------------------- #

_NUMBER = ("number", "नंबर", "नम्बर", "নম্বর", "নাম্বার", "નંબર", "ਨੰਬਰ", "ନମ୍ବର", "நம்பர", "எண்", "నంబర", "నెంబర",
           "ನಂಬರ", "ಸಂಖ್ಯೆ", "നമ്പർ", "നമ്പറ")
_LIST = ("list", "database", "records", "लिस्ट", "सूची", "यादी", "লিস্ট", "তালিকা", "લિસ્ટ", "યાદી", "ਲਿਸਟ", "ਸੂਚੀ", "ଲିଷ୍ଟ",
         "ତାଲିକା", "லிஸ்ட", "பட்டியல", "లిస్ట", "జాబితా", "ಲಿಸ್ಟ", "ಪಟ್ಟಿ", "ലിസ്റ്റ", "പട്ടിക", "yadi", "talika")
_ME = affirm._words(
    "me my us mujhe mujhko hume humein mera meri naam name mala majha maza amake amar mane maru mainu mera mora mote",
    "ennai en ennoda nannu naa naa nanna nannannu enne ente peru hesaru per",
    "मुझे मुझको हमें मेरा मेरी नाम मला माझा माझं माझे नाव আমাকে আমার নাম મને મારો મારું નામ ਮੈਨੂੰ ਮੇਰਾ ਨਾਮ ਨਾਂ ମୋତେ ମୋର ମୋ ନାମ",
    "என்னை என் என்னோட பெயர் பேர் నన్ను నా పేరు ನನ್ನನ್ನು ನನ್ನ ಹೆಸರು എന്നെ എന്റെ പേര്",
)
_REMOVE = affirm._phrases(
    "remove", "delete", "erase", "take", "strike", "drop", "get",
    "hata do", "hata dijiye", "hata dijiyega", "hata dena", "hata den", "hatao", "hataiye", "hatana", "hatwa do",
    "nikal do", "nikaal do", "nikal dijiye", "nikaal dijiye", "nikalo", "nikaalo", "kaat do", "mita do",
    "delete karo", "delete kar do", "delete kar dijiye", "remove karo", "remove kar do", "remove kar dijiye",
    "हटा दो", "हटा दीजिए", "हटा दें", "हटाओ", "हटाइए", "हटाना", "निकाल दो", "निकाल दीजिए", "निकालो", "मिटा दो",
    "डिलीट करो", "डिलीट कर दो", "डिलीट कर दीजिए", "रिमूव करो", "रिमूव कर दो",
    "kadha", "kadhun taka", "kadhun taak", "hatva", "काढा", "काढून टाका", "काढून टाक", "हटवा", "डिलीट करा",
    "muche din", "muche felun", "soriye din", "bad din", "baad din", "মুছে দিন", "মুছে ফেলুন", "সরিয়ে দিন", "বাদ দিন",
    "kadhi nakho", "kadhi nakhjo", "kadhi do", "કાઢી નાખો", "કાઢી નાખજો", "કાઢી દો", "દૂર કરો", "હટાવી દો",
    "hata deo", "hata dio", "kadh deo", "kadd deo", "ਹਟਾ ਦਿਓ", "ਹਟਾ ਦੇਵੋ", "ਕੱਢ ਦਿਓ", "ਕੱਟ ਦਿਓ",
    "hatai diantu", "kadhi diantu", "ହଟାଇ ଦିଅନ୍ତୁ", "ହଟାନ୍ତୁ", "କାଢ଼ି ଦିଅନ୍ତୁ", "କାଢି ଦିଅନ୍ତୁ",
    "eduthudunga", "edutidunga", "eduthu vidunga", "neekunga", "neekkunga", "neekidunga", "remove pannunga",
    "delete pannunga", "எடுத்துடுங்க", "எடுத்திடுங்க", "எடுத்து விடுங்க", "எடுத்து விடுங்கள்", "நீக்குங்க", "நீக்குங்கள்",
    "நீக்கிடுங்க", "நீக்கி விடுங்கள்",
    "teeseyandi", "theeseyandi", "tiseyandi", "tolaginchandi", "remove cheyandi", "delete cheyandi", "తీసేయండి",
    "తీసివేయండి", "తొలగించండి", "డిలీట్ చేయండి",
    "tegedu haki", "tegeduhaki", "tegediri", "tegeyiri", "remove madi", "delete madi", "ತೆಗೆದುಹಾಕಿ", "ತೆಗೆದು ಹಾಕಿ",
    "ತೆಗೆಯಿರಿ", "ತೆಗೆದುಬಿಡಿ", "ಡಿಲೀಟ್ ಮಾಡಿ",
    "ozhivakku", "ozhivakkoo", "ozhivakkanam", "neekkam cheyyu", "neekku", "remove cheyyu", "ഒഴിവാക്കൂ", "ഒഴിവാക്കണം",
    "ഒഴിവാക്കുക", "നീക്കം ചെയ്യൂ", "നീക്കം ചെയ്യണം", "നീക്കൂ", "മാറ്റണം",
)
#: "From your", and what else may stand in such a request.
_FROM = _BETWEEN | _ME | affirm._words(
    "off from out of our calling call phone contact marketing and a please se apni aapki apne aapke tumhari ke ka ki ko",
    "से अपनी आपकी अपने आपके की के का कॉलिंग तुमच्या तून मधून tumchya tun madhun theke apnader apnar থেকে আপনাদের আপনার",
    "માંથી તમારી તમારા mathi tamari ਤੋਂ ਵਿੱਚੋਂ ਵਿਚੋਂ ਆਪਣੀ ਤੁਹਾਡੀ ton vicho apni tuhadi ରୁ ଆପଣଙ୍କ apananka ru",
    "இருந்து இருந்து உங்க உங்கள் unga irundhu irunthu nunchi nundi mee నుంచి నుండి మీ ninda nimma ನಿಂದ ನಿಮ್ಮ ninnu ningalude",
    "നിന്ന് നിന്നും നിങ്ങളുടെ ta টা ah la",
)

# -- whose calls, and whether it is meant at all ------------------------------- #

_NEGATIONS = affirm._phrases("don't", "dont", "do not", "never", "not")
#: From a negation to what it undoes: "don't (ever) stop calling", "I don't want (you) to opt out".
_UNDOES = affirm._phrases(
    "ever", "please", "want to", "want you to", "wish to", "need to", "need you to", "ask to", "ask you to",
    "asking you to", "asked you to", "going to", "trying to", "saying",
)
#: After the request: "unsubscribe mat karo".
_NOT_AFTER = affirm._words("mat nahi nahin मत नहीं")
_CALL_VERB = affirm._words("call phone ring")
#: After "don't call", these do not name who is not to be called.
_NOBODY = affirm._words(
    "i i'm im i've you your we it it's its this these that that's and or because if so as not no just ok okay bye",
    "thanks thank sorry leave stop remove with about for mat nahi nahin haan yes please sir madam number numbers back unless nobody",
)
_SOMEBODY = affirm._words("a an the anyone anybody somebody someone everyone police")
#: "Doctor ko call mat karo": the word before one of these is who is not to be called.
_TO = affirm._words("ko को ਨੂੰ nu noo")
#: Unless it is the caller, or a time.
_CALLER = _ME | _WHEN | affirm._words(
    "mere mujh hum ham apne mereko humlog aap aapko aapka tum log logon is isi iss inn din week hafte baar month",
    "मेरे मुझ हम अपने आप तुम लोग लोगों इस इसी दिन हफ्ते बार महीने ਮੇਰੇ ਅਸੀਂ ਇਸ",
    "আমাদেরকে અમને எங்களுக்கு మాకు ನಮಗೆ ഞങ്ങൾക്ക് ଆମକୁ",
)
_THEM = affirm._words("unko usko unhe use inko kisiko unhein उनको उसको उन्हें उसे किसीको")
#: The same as an ending: "ডাক্তারকে", "ડોક્ટરને", "டாக்டருக்கு".
_TO_ENDINGS = ("কে", "ને", "ांना", "ाला", "க்கு", "கிட்ட", "కి", "కు", "ಗೆ", "ക്ക്", "ക്കു", "ଙ୍କୁ")
#: A child playing with a phone.
_CHILD = affirm._words("beta baccha bachcha bachche बेटा बच्चा बच्चे")

_ENGLISH_REMOVE = {"remove", "delete", "erase", "take", "strike", "drop", "get"}


def _phrase_at(tokens: list[str], at: int, phrases: list[list[str]]) -> int:
    """How long the phrase is that starts here; 0 when there is none."""
    return next((len(p) for p in phrases if tokens[at : at + len(p)] == p), 0)


def _skip(tokens: list[str], at: int) -> range:
    """Where the second part may start, when the first ended before ``at``."""
    last = at
    while last < len(tokens) and last - at < _MAX_BETWEEN and tokens[last] in _BETWEEN:
        last += 1
    return range(at, last + 1)


def _undone(tokens: list[str], start: int, end: int) -> str | None:
    """The kind of a request that is negated; None when it is not. "Don't stop calling
    me" asks for nothing; "you never stop calling me" may ask for a lot."""
    if tokens[start] == "lose" and tokens[max(start - 1, 0) : start] == ["you"]:
        return ""  # "did you lose my number?"
    for way in (*_UNDOES, []):
        before = start - len(way)
        if before < 0 or tokens[before:start] != way:
            continue
        for no in _NEGATIONS:
            first = before - len(no)
            if first >= 0 and tokens[first:before] == no:
                return "aside" if tokens[max(first - 1, 0) : first] in (["you"], ["they"], ["people"]) else ""
    if tokens[start] != "stop" and set(tokens[end : end + 1]) & _NOT_AFTER and "chahiye" not in tokens[end : end + 2]:
        return ""
    return None


def _whom(tokens: list[str], start: int, end: int) -> str | None:
    """The kind of "don't call" when it names somebody else; None when it does not.
    ``aside`` when that is not sure."""
    if tokens[start] not in _NOUN:  # "don't call ..."
        if tokens[end - 1] not in _CALL_VERB or "want" in tokens[start:end] or "no" in tokens[start:end]:
            return None
        whom = tokens[end : end + 1]
        if whom == ["the"] and tokens[end + 1 : end + 2] == ["number"]:
            return None
        if not whom or whom[0] in _NOBODY or (whom[0] not in _SOMEBODY and _may_surround(whom[0])):
            if whom == ["me"] and set(tokens[end + 1 : end + 2]) & {"a", "an", "the"}:
                return ""  # "don't call me an ambulance"
            if whom == ["my"] and not "".join(tokens[end + 1 : end + 2]).startswith(("number", "phone", "mobile", "cell")):
                return "aside"
            return None
        return "" if whom[0] in _SOMEBODY else "aside"

    at = start
    while at and (tokens[at - 1] in _BETWEEN or tokens[at - 1] in _WHEN) and tokens[at - 1] not in _TO:
        at -= 1
    around = set(tokens[at:start])
    if around & _ME:
        return None  # "mujhe call mat karo, bhai ko karo"
    said = tokens[at - 1] if at else ""
    if said in _THEM:
        return "aside"  # a relative may have picked up
    if said in _TO and at > 1:
        return _other(tokens[at - 2])
    if said.endswith(_TO_ENDINGS) and not said.startswith(_NUMBER) and said not in _CALLER | _BETWEEN:
        return "aside"
    if said in ("ke", "ne") and at > 1 and tokens[start + 1 : start + 2] and tokens[start + 1][:3] in ("kor", "na"):
        return _other(tokens[at - 2])
    for after in (end + 1, end + 2):  # "call mat karna papa ko"
        if after < len(tokens) and tokens[after] in _TO:
            return _other(tokens[after - 1])
    return None


def _other(word: str) -> str | None:
    if word in _CALLER or word.startswith(_NUMBER) or word[0].isdigit():
        return None
    return "aside" if word in _PLACES else ""


def _request_at(tokens: list[str], at: int) -> tuple[int, str]:
    """``(length, kind)`` of the request that starts here. Length 0: none. Kind "":
    it only looks like one."""
    length, kind = _looks_like(tokens, at)
    if length and kind:
        end = at + length
        calls = tokens[at] in _NOUN or tokens[end - 1] in _NOUN
        other = _undone(tokens, at, end) if not calls or tokens[at] == "stop" else _whom(tokens, at, end)
        kind = kind if other is None else other
    return length, kind


def _looks_like(tokens: list[str], at: int) -> tuple[int, str]:
    if whole := _phrase_at(tokens, at, _WHOLE):
        about_what = tokens[at + whole : at + whole + 2] == ["from", "what"]
        return whole, "" if about_what else _kind(tokens, at, at + whole)
    if length := _off_the_list(tokens, at):
        return length, "clear"
    if tokens[at] in _NOUN:
        for then in _skip(tokens, at + 1):
            if length := _phrase_at(tokens, then, _NOT_THAT):
                thing = tokens[at] in _DEVICE and _phrase_at(tokens, then, _OF_A_THING) == length
                return then + length - at, _kind(tokens, at, then + length, thing=thing)
    # Every one of them, not only the longest: "don't" also begins "don't want".
    for phrase in _NOT_THIS:
        if tokens[at : at + len(phrase)] == phrase:
            for then in _skip(tokens, at + len(phrase)):
                if then < len(tokens) and tokens[then] in _NOUN:
                    if phrase == ["never"] and at and tokens[at - 1] in ("you", "they", "he", "she"):
                        return then + 1 - at, ""  # "you never call me back"
                    thing = tokens[then] in _DEVICE and phrase in _OF_A_THING
                    return then + 1 - at, _kind(tokens, at, then + 1, thing=thing)
    return 0, ""


def _kind(tokens: list[str], start: int, end: int, *, thing: bool = False) -> str:
    before = after = 0
    while before < min(_NEAR, start) and _may_surround(tokens[start - before - 1]):
        before += 1
    while after < min(_NEAR, len(tokens) - end) and _may_surround(tokens[end + after]):
        after += 1
    near = tokens[start - before : end + after]
    if thing:
        if _YOURS & set(tokens[max(start - 1, 0) : end + 1]):
            return "aside"
        # "Phone band karo yaar": the calls, or what rings in the room.
        off = {"band", "बंद"} & set(tokens[start:end])
        return "aside" if off and not _CHILD & set(tokens[end : end + 2]) else ""
    if set(near) & _FOR_GOOD or affirm._take(near, _FOR_GOOD_PHRASES) is not None:
        return "clear"
    around = tokens[start - before : start] + tokens[end : end + after]
    if any(
        (word in _WHEN and around[max(i - 1, 0) : i] != ["i"]) or word[0].isdigit()  # "I am" is no time
        for i, word in enumerate(around)
    ):
        return "later"
    if any(word in _WHEN for word in tokens[start:end]):
        return "later"
    following = tokens[end : end + 3]
    whom = following[1:2] if following[:1] in (["me"], ["my"], ["the"]) else []
    if set(whom) & (_PLACES | _TITLES) or set(tokens[max(start - 4, 0) : start]) & _PLACES:
        return "aside"
    return "clear"


def _may_surround(word: str) -> bool:
    return word in _AROUND or word in _WHEN or word in _FOR_GOOD or word[0].isdigit()


def _off_the_list(tokens: list[str], at: int) -> int:
    """"Remove me from your list", "mera number list se hata do": a word for removing,
    and around it only the number, or the person and the list. The length, or 0."""

    def belongs(word: str) -> bool:
        return word in _FROM or word.startswith(_NUMBER) or word.startswith(_LIST)

    if not belongs(tokens[at]) and tokens[at] not in _ENGLISH_REMOVE:
        return 0
    verb = at
    while verb < len(tokens) and verb - at < 9 and not (length := _phrase_at(tokens, verb, _REMOVE)):
        if not belongs(tokens[verb]):
            return 0
        verb += 1
    if verb - at >= 9 or verb >= len(tokens):
        return 0
    end = verb + length
    while end < len(tokens) and end - verb - length < 8 and belongs(tokens[end]):
        end += 1
    words = tokens[at:verb] + tokens[verb + length : end]
    number, listed = (any(w.startswith(stems) for w in words) for stems in (_NUMBER, _LIST))
    if tokens[verb] in ("take", "strike", "drop", "get") and length == 1:
        return end - at if listed and (number or _ME & set(words)) else 0
    if tokens[verb] in _ENGLISH_REMOVE and length == 1 and not (set(words) & (_ME | {"this"}) and words[-1] != "my"):
        return 0  # "delete the number of my brother"
    return end - at if number or (listed and _ME & set(words)) else 0


def _hear(tokens: list[str]) -> tuple[set[str], list[str]]:
    """The kinds of request in ``tokens``, and the words that are left without them
    and without the small words around them."""
    kinds, rest, at = set(), [], 0
    while at < len(tokens):
        length, kind = _request_at(tokens, at)
        if length and kind:
            kinds.add(kind)
            at += length
        else:
            rest += tokens[at : at + max(length, 1)]
            at += max(length, 1)
    return kinds, [word for word in rest if word not in _BETWEEN] if kinds else rest


_COME_BACK = affirm._phrases(
    "call me", "ring me", "phone me", "call my", "call after", "call before", "call at", "call on", "call in",
    "call later", "call tomorrow", "call then", "call back", "can call", "please call", "do call", "just call",
    "sure call", "may call", "call karo", "call karna", "call karein", "call kijiye", "call kijiyega", "call kar lena",
    "call kar lijiye", "call kar dena", "call kar do", "call kar sakte", "phone karo", "phone karna", "phone kijiye",
    "phone kar lena", "phone kar dena", "कॉल करो", "कॉल करना", "कॉल करें", "कॉल कीजिए", "कॉल कर लेना", "फोन करो",
    "फोन करना", "फोन कीजिए", "फोन कर लेना",
)
#: "... shaam ko karna": after a time, these are enough.
_DO_IT = affirm._words(
    "call karo karna karein kijiye kijiyega lena lijiye करो करना करें कीजिए कीजिएगा लेना लीजिए करा kara करावा",
    "korun korben koro করুন করবেন করো karo karjo કરો કરજો ਕਰੋ ਕਰਿਓ kareo kario karantu karibe କରନ୍ତୁ କରିବେ",
    "pannunga pannu பண்ணுங்க பண்ணுங்கள் cheyandi cheyyandi చేయండి చెయ్యండి madi maadi ಮಾಡಿ cheyyu cheyyoo vilikku ചെയ്യൂ വിളിക്കൂ",
)
_LATER = _WHEN | affirm._words("later baad बाद নಂತರ পরে pore પછી pachi ਬਾਅਦ ପରେ அப்புறம் apram తర్వాత tarvata ಆಮೇಲೆ amele പിന്നെ pinne नंतर nantar")
_COMPLAINS = affirm._words("why you they people kyu kyun kyon log aap police kaha told said क्यों लोग आप पुलिस")
#: Their "call karo" is no invitation.
_UNDONE = affirm._words("mat band nahi nahin na stop not don't never मत बंद नहीं न ना না નહીં ના ਨਾ ਨਹੀਂ ନାହିଁ")


def _invites(words: list[str]) -> bool:
    """"Call me after 5", "shaam ko karna": calls are welcome, then or there."""
    said = set(words)
    if said & _UNDONE:
        return False
    if affirm._take(words, _COME_BACK) is not None:
        return not said & _COMPLAINS or bool(said & {"can", "may"})
    return bool(said & _DO_IT and (said & _LATER or any(word[0].isdigit() for word in words)))


def _request_in(text: str) -> str:
    """``clear``, ``later``, ``aside``, or "" when nobody asked for anything."""
    kinds, rest = _hear(affirm._tokens(text))
    if "clear" in kinds:
        return "clear"
    if "later" in kinds and _invites(rest):
        return "aside" if "aside" in kinds else ""  # they said when to call
    return next(iter(sorted(kinds)), "")


def _without_requests(tokens: list[str]) -> list[str] | None:
    kinds, rest = _hear(tokens)
    return rest if kinds else None


def asks_to_stop(text: str) -> bool:
    """Reason enough to ask :data:`QUESTIONS`."""
    return _request_in(text) != ""


def asks_clearly(text: str) -> bool:
    """Beyond doubt, so that nothing said afterwards takes it back."""
    return _request_in(text) == "clear"


def agrees(reply: str) -> bool:
    """Is this a clear yes to "should we stop all calls to this number?"

    "Haan, band kar do" is one, though :func:`affirm.classify` hears a "stop" in
    it. What is left besides the request must be a yes, or nothing.
    """
    tokens = affirm._tokens(reply)
    if not tokens or "?" in reply or len(tokens) > affirm.MAX_WORDS:
        return False
    if _request_in(reply) in ("later", "aside"):
        return False  # "yes, don't call me now" is not "never again"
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
    tokens = affirm._take(tokens, _NEVER_BUT) or tokens
    return (
        affirm.classify(reply) is affirm.Answer.NO
        and _without_requests(tokens) is None
        and affirm._take(tokens, _UNWANTED) is None
        and affirm._take(tokens, _AGREES) is None
    )


def _takes_back(reply: str) -> bool:
    """The answer of somebody who only asked for another time or place."""
    tokens = affirm._tokens(reply)
    kind = _request_in(reply)
    if kind == "clear":
        return False
    rest = _hear(tokens)[1]
    others = [word for word in rest if affirm.classify(word) is not affirm.Answer.NO]
    # "No, just not before 5". Without the no, "don't call me now" may mean either.
    said_no = kind == "later" and len(others) < len(rest) and affirm._take(tokens, _UNWANTED) is None
    return said_no or _invites(others)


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
    #: clearly asked, and answered the question with no, or with a better time.
    #: ``nothing``: it never came up.
    verdict: Literal["nothing", "refused", "unconfirmed", "confirmed"]
    question: str = ""
    reply: str = ""


def read(turns: Iterable[tuple[str, str]]) -> Heard:
    """Judge a transcript of ``(speaker, text)``: ``agent`` or ``user``.

    Nothing undoes a confirmed request, and no answer takes back a clear one:
    "no" after "call mat karo" may well mean "no calls".
    """
    clear = maybe = False
    heard = Heard("nothing")
    question: str | None = None
    replies: list[str] = []
    for speaker, text in turns:
        if speaker == "agent":
            question, replies = (text, []) if is_question(text) else (None, [])
            continue
        if speaker != "user":
            continue
        kind = _request_in(text)
        clear = clear or kind == "clear"
        if question is None:
            maybe = maybe or kind != ""
            if (clear or maybe) and heard.verdict != "unconfirmed":
                heard = Heard("unconfirmed")
            continue
        # Said right after the question; one answer may come in pieces.
        replies.append(text)
        reply = " ".join(replies)
        if agrees(reply):
            return Heard("confirmed", question, reply)
        if not clear and (_refuses(reply) or _takes_back(reply)):
            maybe = False
            heard = Heard("refused", question, reply)
        else:
            heard = Heard("unconfirmed", question, reply)
    return heard
