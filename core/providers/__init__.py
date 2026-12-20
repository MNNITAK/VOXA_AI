"""Provider abstraction layer.

Importing this package registers every adapter. Registration is import-time and
side-effecting by design: the dashboard, the credential vault and the failover
chain all enumerate :mod:`core.providers.registry`, so a provider that is
imported here is automatically available everywhere with no further wiring.

To add a provider: write the adapter, decorate it with ``@register``, and add
one import line below.
"""

from core.providers import registry
from core.providers.base import (
    AudioChunk,
    AudioFormat,
    BaseProvider,
    LLMDelta,
    LLMProvider,
    LLMResponse,
    Message,
    Pricing,
    ProviderAuthError,
    ProviderError,
    ProviderInfo,
    ProviderNotConfigured,
    ProviderRateLimited,
    ProviderTimeout,
    STTProvider,
    STTStream,
    ToolCall,
    Transcript,
    TTSProvider,
    Usage,
    Voice,
    VoiceSettings,
)
from core.providers.chain import BREAKERS, AllProvidersFailed, ProviderChainRuntime
from core.providers.registry import (
    ChainedCredentialResolver,
    CredentialResolver,
    DictCredentialResolver,
    EnvCredentialResolver,
    build_llm_chain,
    build_stt_chain,
    build_tts_chain,
    catalogue,
)

# --- adapter registration (imported for side effect) ----------------------
from core.providers.llm import anthropic as _llm_anthropic  # noqa: F401,E402
from core.providers.llm import azure as _llm_azure  # noqa: F401,E402
from core.providers.llm import gemini as _llm_gemini  # noqa: F401,E402
from core.providers.llm import groq as _llm_groq  # noqa: F401,E402
from core.providers.llm import openai as _llm_openai  # noqa: F401,E402
from core.providers.llm import openrouter as _llm_openrouter  # noqa: F401,E402
from core.providers.stt import assemblyai as _stt_assemblyai  # noqa: F401,E402
from core.providers.stt import azure as _stt_azure  # noqa: F401,E402
from core.providers.stt import deepgram as _stt_deepgram  # noqa: F401,E402
from core.providers.stt import google as _stt_google  # noqa: F401,E402
from core.providers.stt import openai as _stt_openai  # noqa: F401,E402
from core.providers.stt import sarvam as _stt_sarvam  # noqa: F401,E402
from core.providers.tts import azure as _tts_azure  # noqa: F401,E402
from core.providers.tts import cartesia as _tts_cartesia  # noqa: F401,E402
from core.providers.tts import deepgram as _tts_deepgram  # noqa: F401,E402
from core.providers.tts import elevenlabs as _tts_elevenlabs  # noqa: F401,E402
from core.providers.tts import openai as _tts_openai  # noqa: F401,E402
from core.providers.tts import rumik as _tts_rumik  # noqa: F401,E402
from core.providers.tts import sarvam as _tts_sarvam  # noqa: F401,E402

__all__ = [
    "BREAKERS",
    "AllProvidersFailed",
    "AudioChunk",
    "AudioFormat",
    "BaseProvider",
    "ChainedCredentialResolver",
    "CredentialResolver",
    "DictCredentialResolver",
    "EnvCredentialResolver",
    "LLMDelta",
    "LLMProvider",
    "LLMResponse",
    "Message",
    "Pricing",
    "ProviderAuthError",
    "ProviderChainRuntime",
    "ProviderError",
    "ProviderInfo",
    "ProviderNotConfigured",
    "ProviderRateLimited",
    "ProviderTimeout",
    "STTProvider",
    "STTStream",
    "TTSProvider",
    "ToolCall",
    "Transcript",
    "Usage",
    "Voice",
    "VoiceSettings",
    "build_llm_chain",
    "build_stt_chain",
    "build_tts_chain",
    "catalogue",
    "registry",
]
