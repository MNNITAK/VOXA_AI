"""What the agent says when it can no longer hear the caller and has to hang up.

A fixed line per language, because the caller cannot be asked anything any more
and the model is not needed to say goodbye. Languages without a voice are spoken
to in the one they are answered in (``languages.spoken_language``).
"""

from __future__ import annotations

from core.config import languages

_ENGLISH = (
    "I'm sorry, I can't hear you because of a technical problem on our side, "
    "so I have to end this call. Thank you."
)

#: By base language: every Indian language the agent has a voice for.
CANNOT_HEAR: dict[str, str] = {
    "en": _ENGLISH,
    "hi": "माफ़ कीजिए, हमारी तरफ़ की एक तकनीकी समस्या के कारण मुझे आपकी आवाज़ नहीं आ रही है, "
    "इसलिए मुझे यह कॉल समाप्त करनी होगी। धन्यवाद।",
    "bn": "দুঃখিত, আমাদের দিকে একটি প্রযুক্তিগত সমস্যার কারণে আমি আপনার কথা শুনতে পাচ্ছি না, "
    "তাই আমাকে এই কলটি শেষ করতে হচ্ছে। ধন্যবাদ।",
    "gu": "માફ કરશો, અમારી તરફની એક ટેકનિકલ સમસ્યાને કારણે મને તમારો અવાજ સંભળાતો નથી, "
    "તેથી મારે આ કૉલ પૂરો કરવો પડશે. આભાર.",
    "kn": "ಕ್ಷಮಿಸಿ, ನಮ್ಮ ಕಡೆಯ ತಾಂತ್ರಿಕ ಸಮಸ್ಯೆಯಿಂದ ನನಗೆ ನಿಮ್ಮ ಧ್ವನಿ ಕೇಳಿಸುತ್ತಿಲ್ಲ, "
    "ಆದ್ದರಿಂದ ನಾನು ಈ ಕರೆಯನ್ನು ಮುಗಿಸಬೇಕಾಗಿದೆ. ಧನ್ಯವಾದಗಳು.",
    "ml": "ക്ഷമിക്കണം, ഞങ്ങളുടെ ഭാഗത്തെ ഒരു സാങ്കേതിക പ്രശ്നം കാരണം എനിക്ക് നിങ്ങളുടെ ശബ്ദം "
    "കേൾക്കാൻ കഴിയുന്നില്ല, അതിനാൽ ഈ കോൾ അവസാനിപ്പിക്കേണ്ടി വരുന്നു. നന്ദി.",
    "mr": "माफ करा, आमच्याकडील तांत्रिक अडचणीमुळे मला तुमचा आवाज ऐकू येत नाही, "
    "त्यामुळे मला हा कॉल संपवावा लागत आहे. धन्यवाद.",
    "or": "କ୍ଷମା କରିବେ, ଆମ ପକ୍ଷରୁ ଏକ ଯାନ୍ତ୍ରିକ ସମସ୍ୟା ଯୋଗୁଁ ମୁଁ ଆପଣଙ୍କ କଥା ଶୁଣିପାରୁନାହିଁ, "
    "ତେଣୁ ମୋତେ ଏହି କଲ୍ ଶେଷ କରିବାକୁ ପଡ଼ୁଛି। ଧନ୍ୟବାଦ।",
    "pa": "ਮਾਫ਼ ਕਰਨਾ, ਸਾਡੇ ਪਾਸੇ ਇੱਕ ਤਕਨੀਕੀ ਸਮੱਸਿਆ ਕਰਕੇ ਮੈਨੂੰ ਤੁਹਾਡੀ ਆਵਾਜ਼ ਨਹੀਂ ਆ ਰਹੀ, "
    "ਇਸ ਲਈ ਮੈਨੂੰ ਇਹ ਕਾਲ ਖ਼ਤਮ ਕਰਨੀ ਪੈ ਰਹੀ ਹੈ। ਧੰਨਵਾਦ।",
    "ta": "மன்னிக்கவும், எங்கள் பக்கத்தில் ஒரு தொழில்நுட்பக் கோளாறு காரணமாக உங்கள் குரல் எனக்குக் "
    "கேட்கவில்லை, அதனால் இந்த அழைப்பை முடிக்க வேண்டியுள்ளது. நன்றி.",
    "te": "క్షమించండి, మా వైపు ఒక సాంకేతిక సమస్య కారణంగా మీ మాట నాకు వినిపించడం లేదు, "
    "అందువల్ల ఈ కాల్‌ను ముగించాల్సి వస్తోంది. ధన్యవాదాలు.",
}


def cannot_hear(language: str | None) -> str:
    """The line in the language a caller speaking ``language`` is answered in."""
    return CANNOT_HEAR.get(languages.get(languages.spoken_language(language)).base, _ENGLISH)
