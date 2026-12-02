# Подключение к LiteLLM

LiteLLM умеет проксировать OpenAI-совместимый `/v1/audio/transcriptions` — этого
достаточно для коротких файлов. Но есть жёсткое ограничение, проверенное на
LiteLLM v1.108.0.

## Что проходит через прокси, а что нет

В `litellm/llms/openai/transcriptions/whisper_transformation.py` ответ апстрима
разбирается так:

```python
if any(key in raw_response_json for key in TranscriptionResponse.model_fields):
    return TranscriptionResponse(**raw_response_json)   # model_fields = {text, usage}
```

Следствие:

| Ответ нашего сервиса | Через LiteLLM |
|---|---|
| `{"text": "..."}` | проходит |
| `{"text": "...", "usage": {...}}` | проходит |
| `{"task","duration","text","segments","words"}` (`verbose_json`) | **TypeError → 500** |

Поэтому через шлюз работает только форма `text`, в которой спикеры размечены
префиксами: `SPEAKER_00: …`. Структурированный ответ (`segments[]`) берите
напрямую из сервиса диаризации — синхронным `verbose_json` или через `/v1/jobs`.

## Конфигурация (пример)

```yaml
model_list:
  - model_name: voice-ru
    litellm_params:
      model: openai/gigaam-v3-e2e-ctc
      api_base: https://voice.clawtech.ru:8445/v1
      api_key: os.environ/VOICE_ASR_KEY
    model_info:
      mode: audio_transcription
      supports_audio_transcription: true
      input_cost_per_second: 0

  - model_name: voice-ru-diarize
    litellm_params:
      model: openai/gigaam-v3-e2e-ctc
      api_base: https://voice.clawtech.ru:8444/v1
      api_key: os.environ/VOICE_ASR_KEY
    model_info:
      mode: audio_transcription
      supports_audio_transcription: true
      input_cost_per_second: 0
```

Вызов:

```bash
curl -s http://<litellm-host>:4000/v1/audio/transcriptions \
  -H "Authorization: Bearer $VIRTUAL_KEY" \
  -F file=@call.mp3 -F model=voice-ru-diarize
# -> {"text": "SPEAKER_00: …\nSPEAKER_01: …"}
```

Таймауты: у прокси по умолчанию `request_timeout` 900 с. Часовой файл в этот
бюджет не влезает (≈15 мин обработки) — такие записи отправляйте в `/v1/jobs`
напрямую.

## Ключи и доступ

* Отдельный ключ для диаризации не нужен: используется тот же `VOICE_ASR_KEY`
  (значение совпадает с `GIGAAM_API_KEY` на voice-хосте).
* Новый алиас надо добавить в список моделей виртуальных ключей
  (`models` в `/key/update` или в БД `litellm`), иначе будет `403`.
* На хосте voice порт 8081 открывается тем же адресам, что и 8080 (публичные
  адреса шлюзов и их IPv6); закрывать дополнительно не нужно — барьер даёт токен.
