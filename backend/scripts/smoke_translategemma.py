import asyncio
import logging
from app.config import settings
from app.services.translation.ollama import OllamaTranslationEngine
from app.services.review.ollama import OllamaReviewEngine

logging.basicConfig(level=logging.INFO)

async def test():
    print("Testing Translation with TranslateGemma...")
    print(f"Ollama Base URL: {settings.ollama_base_url}")
    print(f"Ollama Translation Model: {settings.ollama_translation_model}")
    print(f"Ollama Review Model: {settings.ollama_review_model}")
    
    ollama_trans = OllamaTranslationEngine(
        base_url=settings.ollama_base_url,
        model=settings.ollama_translation_model
    )
    test_texts = ["안녕하세요.", "이것은 로컬 트랜스레이트젬마 번역 테스트입니다.", "끝까지 돌 수 있기를 바랍니다."]
    try:
        translated = await ollama_trans.translate_batch(test_texts)
        print(f"Original: {test_texts}")
        print(f"Translated: {translated}")
        print("✅ TranslateGemma Translation SUCCESS!\n")
    except Exception as e:
        print(f"❌ TranslateGemma Translation FAILED: {e}\n")

    print("Testing Review with Gemma 4 12B...")
    ollama_review = OllamaReviewEngine(
        base_url=settings.ollama_base_url,
        model=settings.ollama_review_model
    )
    try:
        response = await ollama_review._call_api_async(
            "You are a helpful assistant.",
            "Say hello in Japanese.",
            256,
        )
        print(f"Response: {response.strip()}")
        print("✅ Gemma 4 12B Review SUCCESS!\n")
    except Exception as e:
        print(f"❌ Gemma 4 12B Review FAILED: {e}\n")

if __name__ == "__main__":
    asyncio.run(test())
