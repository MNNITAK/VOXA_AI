"""Hindi words compared across scripts."""

from __future__ import annotations

import pytest

from core.nlp.affirm import repeats
from core.nlp.script import key

PAIRS = (
    "haan हाँ,bhej भेज,do दो,theek ठीक,hai है,kar कर,dijiye दीजिए,dijiye दीजिये,mujhse मुझसे,poochna पूछना,abhi अभी,dena देना,"
    "zaroor ज़रूर,accha अच्छा,chhod छोड़,main मैं,nahin नहीं,sakte सकते,ho हो,bata बता,send सेंड,kijiye कीजिए,khud ख़ुद,"
    "wale वाले,jao जाओ,likh लिख,mat मत,bhejo भेजो,aur और"
).split(",")


@pytest.mark.parametrize("pair", PAIRS)
def test_both_scripts_give_one_key(pair):
    latin, hindi = pair.split()
    assert key(latin) == key(hindi)


def test_different_words_stay_different():
    words = "haan nahi mat do de bhejo bhejna kar karo ruko kal aaj ravi asha".split()
    assert len({key(w) for w in words}) == len(words)


def test_a_permission_with_anything_more_is_not_repeated():
    assert repeats("हाँ तुम भेज देना", "tum bhej dena")
    for other in ("tum kal bhej dena", "tum mat bhej dena", "bhej dena", "tum bhej dena kya?"):
        assert not repeats(other, "tum bhej dena"), other
