"""What a call must say first, in every language an agent can speak (ARCHITECTURE §6.4).

Keyed by base language. Add a line here when a voice for a new language is added
to ``core.config.languages``; until then that language gets the English one.
"""

from __future__ import annotations

from core.briefs.daily import MORNING
from core.config.languages import get, spoken_language

#: ``{name}``: the agent. ``{owner}``: the business or person it calls for.
DISCLOSURE = {
    "en": "Hello, this is {name}, an AI assistant calling on behalf of {owner}.",
    "hi": "नमस्ते, मैं {name} हूँ, {owner} की ओर से बात कर रही एक AI असिस्टेंट।",
    "bn": "নমস্কার, আমি {name}, {owner}-এর পক্ষ থেকে ফোন করা একটি AI সহকারী।",
    "gu": "નમસ્તે, હું {name} છું, {owner} તરફથી વાત કરતી એક AI આસિસ્ટન્ટ.",
    "kn": "ನಮಸ್ಕಾರ, ನಾನು {name}, {owner} ಪರವಾಗಿ ಕರೆ ಮಾಡುತ್ತಿರುವ AI ಸಹಾಯಕ.",
    "ml": "നമസ്കാരം, ഞാൻ {name}, {owner}-ന് വേണ്ടി വിളിക്കുന്ന ഒരു AI അസിസ്റ്റന്റ് ആണ്.",
    "mr": "नमस्कार, मी {name}, {owner} यांच्या वतीने बोलणारी एक AI असिस्टंट आहे.",
    "or": "ନମସ୍କାର, ମୁଁ {name}, {owner} ତରଫରୁ କଲ୍ କରୁଥିବା ଏକ AI ସହାୟକ।",
    "pa": "ਸਤ ਸ੍ਰੀ ਅਕਾਲ, ਮੈਂ {name} ਹਾਂ, {owner} ਵੱਲੋਂ ਗੱਲ ਕਰ ਰਹੀ ਇੱਕ AI ਸਹਾਇਕ।",
    "ta": "வணக்கம், நான் {name}, {owner} சார்பாக அழைக்கும் ஒரு AI உதவியாளர்.",
    "te": "నమస్కారం, నేను {name}, {owner} తరఫున కాల్ చేస్తున్న AI అసిస్టెంట్‌ని.",
    "zh": "您好，我是{name}，代表{owner}致电的AI助手。",
    "yue": "你好，我係{name}，代表{owner}打嚟嘅AI助理。",
    "ar": "مرحبًا، أنا {name}، مساعد ذكاء اصطناعي أتصل نيابةً عن {owner}.",
    "es": "Hola, soy {name}, un asistente de inteligencia artificial que llama de parte de {owner}.",
    "fr": "Bonjour, je suis {name}, un assistant IA qui appelle de la part de {owner}.",
    "de": "Hallo, hier ist {name}, ein KI-Assistent. Ich rufe im Auftrag von {owner} an.",
    "pt": "Olá, aqui é {name}, um assistente de inteligência artificial ligando em nome de {owner}.",
    "ja": "こんにちは、{owner}の代わりにお電話しているAIアシスタントの{name}です。",
    "ko": "안녕하세요, {owner}을(를) 대신해 전화드리는 AI 어시스턴트 {name}입니다.",
    "id": "Halo, saya {name}, asisten AI yang menelepon atas nama {owner}.",
    "vi": "Xin chào, tôi là {name}, trợ lý AI gọi thay mặt cho {owner}.",
    "th": "สวัสดีค่ะ ฉันชื่อ {name} เป็นผู้ช่วย AI โทรมาในนามของ {owner}",
    "ru": "Здравствуйте, это {name}, ИИ-ассистент. Я звоню от имени {owner}.",
}
#: The same for an agent that is called. Waiting for native speakers (docs/HUMAN_TODO.md).
ANSWERING = {
    "en": "Hello, this is {name}, the AI assistant of {owner}.",
    "hi": "नमस्ते, मैं {name} हूँ, {owner} की AI असिस्टेंट।",
    "bn": "নমস্কার, আমি {name}, {owner}-এর AI সহকারী।",
    "gu": "નમસ્તે, હું {name} છું, {owner} ની AI આસિસ્ટન્ટ.",
    "kn": "ನಮಸ್ಕಾರ, ನಾನು {name}, {owner} ಅವರ AI ಸಹಾಯಕ.",
    "ml": "നമസ്കാരം, ഞാൻ {name}, {owner}-ന്റെ AI അസിസ്റ്റന്റ് ആണ്.",
    "mr": "नमस्कार, मी {name}, {owner} यांची AI असिस्टंट आहे.",
    "or": "ନମସ୍କାର, ମୁଁ {name}, {owner}ର AI ସହାୟକ।",
    "pa": "ਸਤ ਸ੍ਰੀ ਅਕਾਲ, ਮੈਂ {name} ਹਾਂ, {owner} ਦੀ AI ਸਹਾਇਕ।",
    "ta": "வணக்கம், நான் {name}, {owner}-இன் AI உதவியாளர்.",
    "te": "నమస్కారం, నేను {name}, {owner} యొక్క AI అసిస్టెంట్‌ని.",
}
RECORDING = {
    "en": "This call may be recorded.",
    "hi": "यह कॉल रिकॉर्ड की जा सकती है।",
    "bn": "এই কলটি রেকর্ড করা হতে পারে।",
    "gu": "આ કૉલ રેકોર્ડ થઈ શકે છે.",
    "kn": "ಈ ಕರೆಯನ್ನು ರೆಕಾರ್ಡ್ ಮಾಡಬಹುದು.",
    "ml": "ഈ കോൾ റെക്കോർഡ് ചെയ്തേക്കാം.",
    "mr": "हा कॉल रेकॉर्ड केला जाऊ शकतो.",
    "or": "ଏହି କଲ୍ ରେକର୍ଡ କରାଯାଇପାରେ।",
    "pa": "ਇਹ ਕਾਲ ਰਿਕਾਰਡ ਕੀਤੀ ਜਾ ਸਕਦੀ ਹੈ।",
    "ta": "இந்த அழைப்பு பதிவு செய்யப்படலாம்.",
    "te": "ఈ కాల్ రికార్డ్ చేయబడవచ్చు.",
    "zh": "本次通话可能会被录音。",
    "yue": "呢個通話可能會被錄音。",
    "ar": "قد يتم تسجيل هذه المكالمة.",
    "es": "Esta llamada puede ser grabada.",
    "fr": "Cet appel peut être enregistré.",
    "de": "Dieses Gespräch kann aufgezeichnet werden.",
    "pt": "Esta ligação pode ser gravada.",
    "ja": "この通話は録音される場合があります。",
    "ko": "이 통화는 녹음될 수 있습니다.",
    "id": "Panggilan ini mungkin direkam.",
    "vi": "Cuộc gọi này có thể được ghi âm.",
    "th": "การโทรนี้อาจมีการบันทึกเสียง",
    "ru": "Этот разговор может быть записан.",
}


#: The key of ``context.facts`` that holds what a reminder is about, in the user's words.
REMINDER_FACT = "what to remind them of"
#: How a call to oneself opens, in the languages of India that agents speak. Others
#: keep the agent's own opening. Waiting for native speakers (docs/HUMAN_TODO.md).
_REMINDER = {
    "en": "Hello, here is your reminder: {text}. Is it done, or shall I call again later?",
    "hi": "नमस्ते, आपको याद दिलाना था: {text}. यह हो गया, या थोड़ी देर में फिर कॉल करूँ?",
    "bn": "নমস্কার, আপনাকে মনে করিয়ে দিচ্ছি: {text}. কাজটা হয়ে গেছে, নাকি একটু পরে আবার ফোন করব?",
    "gu": "નમસ્તે, તમને યાદ અપાવવાનું હતું: {text}. આ થઈ ગયું, કે થોડી વાર પછી ફરી ફોન કરું?",
    "kn": "ನಮಸ್ಕಾರ, ನಿಮಗೆ ನೆನಪಿಸಬೇಕಿತ್ತು: {text}. ಇದು ಆಯಿತೇ, ಅಥವಾ ಸ್ವಲ್ಪ ಹೊತ್ತಿನ ನಂತರ ಮತ್ತೆ ಕರೆ ಮಾಡಲೇ?",
    "ml": "നമസ്കാരം, നിങ്ങളെ ഓർമ്മിപ്പിക്കാനാണ് വിളിച്ചത്: {text}. ഇത് കഴിഞ്ഞോ, അതോ കുറച്ചു കഴിഞ്ഞ് വീണ്ടും വിളിക്കട്ടെ?",
    "mr": "नमस्कार, तुम्हाला आठवण करून द्यायची होती: {text}. हे झालं का, की थोड्या वेळाने पुन्हा फोन करू?",
    "or": "ନମସ୍କାର, ଆପଣଙ୍କୁ ମନେ ପକାଇବାର ଥିଲା: {text}. ଏହା ହୋଇଗଲା, ନା ଟିକେ ପରେ ପୁଣି କଲ୍ କରିବି?",
    "pa": "ਸਤ ਸ੍ਰੀ ਅਕਾਲ, ਤੁਹਾਨੂੰ ਯਾਦ ਕਰਵਾਉਣਾ ਸੀ: {text}. ਇਹ ਹੋ ਗਿਆ, ਜਾਂ ਥੋੜ੍ਹੀ ਦੇਰ ਬਾਅਦ ਫਿਰ ਕਾਲ ਕਰਾਂ?",
    "ta": "வணக்கம், உங்களுக்கு நினைவூட்ட வேண்டியது: {text}. இது முடிந்ததா, அல்லது சிறிது நேரம் கழித்து மீண்டும் அழைக்கட்டுமா?",
    "te": "నమస్కారం, మీకు గుర్తు చేయాల్సింది: {text}. ఇది అయిపోయిందా, లేక కొంచెం సేపటి తర్వాత మళ్ళీ కాల్ చేయనా?",
}
_WAKEUP = {
    "en": "Hello, this is your wake-up call. Are you awake?",
    "hi": "नमस्ते, यह आपकी जगाने वाली कॉल है। क्या आपकी नींद खुल गई?",
    "bn": "নমস্কার, আপনাকে ঘুম থেকে তোলার জন্য ফোন করেছি। আপনার ঘুম ভেঙেছে?",
    "gu": "નમસ્તે, તમને જગાડવા માટે ફોન કર્યો છે. તમારી ઊંઘ ઊડી ગઈ?",
    "kn": "ನಮಸ್ಕಾರ, ನಿಮ್ಮನ್ನು ಎಬ್ಬಿಸಲು ಕರೆ ಮಾಡಿದ್ದೇನೆ. ನಿಮಗೆ ಎಚ್ಚರವಾಯಿತೇ?",
    "ml": "നമസ്കാരം, നിങ്ങളെ ഉണർത്താനാണ് വിളിച്ചത്. നിങ്ങൾ ഉണർന്നോ?",
    "mr": "नमस्कार, तुम्हाला उठवण्यासाठी फोन केला आहे. तुम्हाला जाग आली का?",
    "or": "ନମସ୍କାର, ଆପଣଙ୍କୁ ଉଠାଇବା ପାଇଁ କଲ୍ କରିଛି। ଆପଣଙ୍କ ନିଦ ଭାଙ୍ଗିଲା କି?",
    "pa": "ਸਤ ਸ੍ਰੀ ਅਕਾਲ, ਤੁਹਾਨੂੰ ਜਗਾਉਣ ਲਈ ਕਾਲ ਕੀਤੀ ਹੈ। ਕੀ ਤੁਹਾਡੀ ਨੀਂਦ ਖੁੱਲ੍ਹ ਗਈ?",
    "ta": "வணக்கம், உங்களை எழுப்புவதற்காக அழைத்தேன். நீங்கள் எழுந்துவிட்டீர்களா?",
    "te": "నమస్కారం, మిమ్మల్ని నిద్ర లేపడానికి కాల్ చేశాను. మీకు మెలకువ వచ్చిందా?",
}
#: ``{owner}``: the user. Nothing private comes before they say that it is them.
_MORNING = {
    "en": "Hello, I am calling with your morning briefing. Am I speaking with {owner}?",
    "hi": "नमस्ते, आपकी सुबह की जानकारी देने के लिए कॉल है। क्या मेरी बात {owner} से हो रही है?",
    "bn": "নমস্কার, আপনার সকালের খবর জানাতে ফোন করেছি। আমি কি {owner}-এর সঙ্গে কথা বলছি?",
    "gu": "નમસ્તે, તમારી સવારની માહિતી આપવા ફોન કર્યો છે. શું મારી વાત {owner} સાથે થઈ રહી છે?",
    "kn": "ನಮಸ್ಕಾರ, ನಿಮ್ಮ ಬೆಳಗಿನ ಮಾಹಿತಿ ತಿಳಿಸಲು ಕರೆ ಮಾಡಿದ್ದೇನೆ. ನಾನು {owner} ಅವರ ಜೊತೆ ಮಾತನಾಡುತ್ತಿದ್ದೇನೆಯೇ?",
    "ml": "നമസ്കാരം, നിങ്ങളുടെ രാവിലത്തെ വിവരങ്ങൾ പറയാനാണ് വിളിച്ചത്. ഞാൻ സംസാരിക്കുന്നത് {owner}-നോടാണോ?",
    "mr": "नमस्कार, तुमची सकाळची माहिती सांगण्यासाठी फोन केला आहे. माझं बोलणं {owner} यांच्याशी होत आहे का?",
    "or": "ନମସ୍କାର, ଆପଣଙ୍କ ସକାଳର ସୂଚନା ଦେବା ପାଇଁ କଲ୍ କରିଛି। ମୁଁ କ'ଣ {owner}ଙ୍କ ସହ କଥା ହେଉଛି?",
    "pa": "ਸਤ ਸ੍ਰੀ ਅਕਾਲ, ਤੁਹਾਡੀ ਸਵੇਰ ਦੀ ਜਾਣਕਾਰੀ ਦੇਣ ਲਈ ਕਾਲ ਕੀਤੀ ਹੈ। ਕੀ ਮੇਰੀ ਗੱਲ {owner} ਨਾਲ ਹੋ ਰਹੀ ਹੈ?",
    "ta": "வணக்கம், உங்கள் காலைத் தகவல்களைச் சொல்ல அழைத்தேன். நான் {owner} அவர்களுடன் பேசுகிறேனா?",
    "te": "నమస్కారం, మీ ఉదయం సమాచారం చెప్పడానికి కాల్ చేశాను. నేను {owner} గారితో మాట్లాడుతున్నానా?",
}
_EVENING = {
    "en": "Hello, I am calling with your evening wrap-up. Am I speaking with {owner}?",
    "hi": "नमस्ते, आपके आज के दिन का हाल बताने के लिए कॉल है। क्या मेरी बात {owner} से हो रही है?",
    "bn": "নমস্কার, আপনার আজকের দিনের সারাংশ জানাতে ফোন করেছি। আমি কি {owner}-এর সঙ্গে কথা বলছি?",
    "gu": "નમસ્તે, તમારા આજના દિવસનો સાર આપવા ફોન કર્યો છે. શું મારી વાત {owner} સાથે થઈ રહી છે?",
    "kn": "ನಮಸ್ಕಾರ, ನಿಮ್ಮ ಇಂದಿನ ದಿನದ ಸಾರಾಂಶ ತಿಳಿಸಲು ಕರೆ ಮಾಡಿದ್ದೇನೆ. ನಾನು {owner} ಅವರ ಜೊತೆ ಮಾತನಾಡುತ್ತಿದ್ದೇನೆಯೇ?",
    "ml": "നമസ്കാരം, നിങ്ങളുടെ ഇന്നത്തെ ദിവസത്തിന്റെ ചുരുക്കം പറയാനാണ് വിളിച്ചത്. ഞാൻ സംസാരിക്കുന്നത് {owner}-നോടാണോ?",
    "mr": "नमस्कार, तुमच्या आजच्या दिवसाचा आढावा सांगण्यासाठी फोन केला आहे. माझं बोलणं {owner} यांच्याशी होत आहे का?",
    "or": "ନମସ୍କାର, ଆପଣଙ୍କ ଆଜି ଦିନର ସାରାଂଶ ଦେବା ପାଇଁ କଲ୍ କରିଛି। ମୁଁ କ'ଣ {owner}ଙ୍କ ସହ କଥା ହେଉଛି?",
    "pa": "ਸਤ ਸ੍ਰੀ ਅਕਾਲ, ਤੁਹਾਡੇ ਅੱਜ ਦੇ ਦਿਨ ਦਾ ਹਾਲ ਦੱਸਣ ਲਈ ਕਾਲ ਕੀਤੀ ਹੈ। ਕੀ ਮੇਰੀ ਗੱਲ {owner} ਨਾਲ ਹੋ ਰਹੀ ਹੈ?",
    "ta": "வணக்கம், உங்கள் இன்றைய நாளின் சுருக்கத்தைச் சொல்ல அழைத்தேன். நான் {owner} அவர்களுடன் பேசுகிறேனா?",
    "te": "నమస్కారం, మీ ఈ రోజు సారాంశం చెప్పడానికి కాల్ చేశాను. నేను {owner} గారితో మాట్లాడుతున్నానా?",
}


def reminder_opening(language: str | None, *, kind: str, text: str) -> str | None:
    """Says the reminder itself first, whatever the model does next."""
    base = get(spoken_language(language)).base
    if kind == "wakeup":
        return _WAKEUP.get(base)
    if not text or base not in _REMINDER:
        return None
    return _REMINDER[base].replace("{text}", text.rstrip(" .।!"))


def daily_opening(language: str | None, *, preset: str, owner: str) -> str:
    """Asks whether it is the owner. English where there is no translation: it must be asked."""
    lines = _MORNING if preset == MORNING else _EVENING
    return lines.get(get(spoken_language(language)).base, lines["en"]).replace("{owner}", owner)


def answering(language: str | None, *, name: str, owner: str, recording: bool) -> str:
    """Says that an AI answers, for whom, and that the call may be recorded."""
    return _announce(ANSWERING, language, name=name, owner=owner, recording=recording)


def disclosure(language: str | None, *, name: str, owner: str, recording: bool) -> str:
    """Says that an AI is calling, for whom, and that it may be recorded."""
    return _announce(DISCLOSURE, language, name=name, owner=owner, recording=recording)


def _announce(lines: dict[str, str], language: str | None, *, name: str, owner: str, recording: bool) -> str:
    base = get(spoken_language(language)).base
    if base not in lines or base not in RECORDING:
        base = "en"
    # Not str.format on the result: a name may contain braces.
    said = lines[base].format(name=name, owner=owner)
    return f"{said} {RECORDING[base]}" if recording else said


__all__ = ["ANSWERING", "DISCLOSURE", "RECORDING", "REMINDER_FACT", "answering", "daily_opening", "disclosure", "reminder_opening"]
