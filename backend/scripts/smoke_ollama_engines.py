import asyncio
import logging
from app.config import settings
from app.services.translation.ollama import OllamaTranslationEngine
from app.services.review.ollama import OllamaReviewEngine

logging.basicConfig(level=logging.INFO)

async def test():
    print("Testing Ollama Translation Engine...")
    print(f"Ollama Base URL: {settings.ollama_base_url}")
    print(f"Ollama Model: {settings.ollama_model}")
    
    # Try creating Ollama Translation Engine
    ollama_trans = OllamaTranslationEngine(
        base_url=settings.ollama_base_url,
        model=settings.ollama_translation_model
    )
    test_texts = ["안녕하세요.", "이것은 로컬 젬마 번역 테스트입니다.", "끝까지 돌 수 있기를 바랍니다."]
    try:
        translated = await ollama_trans.translate_batch(test_texts)
        print(f"Original: {test_texts}")
        print(f"Translated: {translated}")
        print("✅ Ollama Translation Engine SUCCESS!\n")
    except Exception as e:
        print(f"❌ Ollama Translation Engine FAILED: {e}\n")

    print("Testing Ollama Review Engine...")
    # Try creating Ollama Review Engine
    ollama_review = OllamaReviewEngine(
        base_url=settings.ollama_base_url,
        model=settings.ollama_review_model
    )
    try:
        # 비동기 교정 호출을 직접 불러 연결을 확인합니다
        response = await ollama_review._call_api_async(
            "You are a helpful assistant.",
            "Say hello in Japanese.",
            256,
        )
        print(f"Response: {response.strip()}")
        print("✅ Ollama Review Engine SUCCESS!\n")
    except Exception as e:
        print(f"❌ Ollama Review Engine FAILED: {e}\n")

if __name__ == "__main__":
    asyncio.run(test())
