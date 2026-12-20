"""What counts as a yes to a read-back (ARCHITECTURE §7.3 step 2)."""

from __future__ import annotations

import pytest

from core.nlp.affirm import Answer, classify

YES = """
yes | Yes. | yes please | yes, go ahead | yeah sure | ok | okay | sure | yep do it | yes, send it | that's right
that’s correct | um yes | yes yes | please go ahead | yes that's fine | yes thank you | do it now | confirm | yes sir
haan | haa | haan haan haan | haan ji | ji haan | haan bhej do | haan, kar do | haan ji bhej dijiye | theek hai | theek hai, bhej do | bilkul
haan theek hai | sahi hai | ok bhej do | yes kar do | haan please | haan haan | haan kar do na | abhi bhej do
हाँ | हां जी | जी हाँ, भेज दो | ठीक है | हाँ, कर दीजिए | बिल्कुल | हाँ ठीक है भेज दीजिए | सही है | यस | ओके | हाँ भेज दो ना
होय | ठीक आहे | হ্যাঁ | ঠিক আছে | હા | ઠીક છે | ਹਾਂ ਜੀ | ਠੀਕ ਹੈ | ହଁ | ஆமாம் | சரி | అవును | సరే | ಹೌದು | ಸರಿ | അതെ | ശരി
"""

#: Each of these was, or could easily be, taken for a yes.
NOT_YES = """
haa haa haa | haa haa | Haa, haa, haa! | હા હા હા | haa haa yes
haan galat hai | yes that's wrong | ok forget it | theek hai chhod do | हाँ बंद करो | haan bhejna mana hai
हाँ, 500 की जगह 5000 | yes send it to Ravi | haan boliye | ok one minute | ok can't
yes but change the amount | ok what? | yes? | haan lekin baad mein | haan 5000 | yes five thousand | yes tomorrow
yes to Ravi | yes send two | ok wait | ok hold on | ok later | ok so | ok bye | ok never mind | yes it's wrong | yes cancel
yes you misheard | yes I was telling my brother | ok I'll think about it | yeah right | right | correct it | ok correct it
yes except the name | yes do it again | yes send it twice | ok thanks | ok don't | ok dont | ok no | yes no | ok stop
fine whatever | ok is that the old number | ok hello | hmm | hmm ok | ok you decide | do not do it | do it later
haan ruko | haan ruk jao | haan rehne do | haan jaane do | theek hai rehne do | haan band karo | theek hai mat bhejo
theek kar do | sahi karo | sahi kar do | theek karo | haan badal do | haan baad mein | haan kal | haan Ravi ko bhej do
haan do baar bhej do | haan sunai nahi diya | haan kya | haan bol | haan suno | haan phir se bolo | haan ek minute
haan sochne do | haan woh wala nahi | accha | accha theek hai chhodo | ji | ji boliye | ji kahiye | haan cancel kar do
हाँ गलत है | हाँ बोलिए | हाँ रुको | हाँ रुकिए | ठीक है छोड़ दो | हाँ रहने दो | हाँ जाने दो | हाँ मत भेजो | हाँ कल भेज दो
हाँ रवि को भेज दो | ठीक कर दो | सही करो | हाँ एक मिनट | हाँ लेकिन | जी | जी बोलिए | हाँ क्या | हाँ पाँच हज़ार | हाँ ५०००
हाँ भेजना मना है | ठीक नहीं है | नहीं | हाँ नहीं | हाँ कैंसल करो | हाँ फिर से बोलो | हाँ 2
হ্যাঁ ভুল | হ্যাঁ পরে | হ্যাঁ না | હા પછી | હા ખોટું | ਹਾਂ ਗਲਤ | ஆமாம் தப்பு | சரி வேண்டாம் | சரி அப்புறம் | అవును తప్పు
సరే వద్దు | ಹೌದು ತಪ್ಪು | ಸರಿ ಬೇಡ | ശരി വേണ്ട | അതെ തെറ്റ് | होय पण | ठीक आहे नको | ହଁ ଭୁଲ
"""

#: Cancels, also when spoken over the read-back.
NO = """
no | nope | no thanks | don't | don't send it | cancel | stop | ok forget it | yes that's wrong | never mind | ok can't
nahi | nahin | mat bhejo | theek hai chhod do | haan galat hai | haan nahi nahi | rehne do | haan bhejna mana hai
नहीं | हाँ बंद करो | मत भेजो | रहने दो | गलत है | नको | না | ના | ਨਹੀਂ | ନା | வேண்டாம் | వద్దు | ಬೇಡ | വേണ്ട
"""

#: Friendly words that hold a "no", but refuse nothing.
UNCLEAR = "no problem | koi baat nahi | why not | haan na | हाँ ना | what | | 👍 | yes yes yes yes yes yes yes yes yes yes yes"


def _cases(text: str) -> list[str]:
    return [c.strip() for line in text.strip().splitlines() for c in line.split("|")]


@pytest.mark.parametrize("said", _cases(YES))
def test_yes(said):
    assert classify(said) is Answer.YES


@pytest.mark.parametrize("said", _cases(NOT_YES))
def test_anything_more_than_a_yes_is_not_a_yes(said):
    assert classify(said) is not Answer.YES


@pytest.mark.parametrize("said", _cases(NO))
def test_no(said):
    assert classify(said) is Answer.NO


@pytest.mark.parametrize("said", _cases(UNCLEAR))
def test_unclear(said):
    assert classify(said) is Answer.UNCLEAR


@pytest.mark.parametrize("yes", ["yes", "ok", "haan", "theek hai", "हाँ", "ठीक है", "ஆமாம்", "సరే"])
@pytest.mark.parametrize("extra", ["Ravi", "500", "५००", "पाँच", "xyzzy", "kal", "कल", "to", "ko", "को", "$5"])
def test_one_unknown_word_is_enough(yes, extra):
    for said in (f"{yes} {extra}", f"{extra} {yes}", f"{yes}, {extra}"):
        assert classify(said) is Answer.UNCLEAR


@pytest.mark.parametrize("said", [
    "हाँ जी, हाँ जी, बिल्कुल, धन्यवाद।",  # from a real call, where the question was repeated instead
    "हाँ। हो। अच्छा जी।", "haan ji thank you", "haan, laga do, shukriya", "ठीक है, धन्यवाद", "theek hai, thank you",
    "kar do, thank you", "ठीक है थैंक यू", "हाँ, सेट कर दीजिए",
])
def test_a_polite_yes_is_a_yes(said):
    assert classify(said) is Answer.YES


@pytest.mark.parametrize("said", [
    "धन्यवाद", "thank you", "अच्छा", "achha ji", "ok thanks", "okay thank you", "haan thank you but at five",
])
def test_thanks_alone_agrees_to_nothing(said):
    assert classify(said) is Answer.UNCLEAR


def test_thanks_do_not_soften_a_no():
    assert classify("नहीं, धन्यवाद") is Answer.NO and classify("no thank you") is Answer.NO
