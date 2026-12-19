from aiogram import Bot
from aiogram.types import Message, MessageEntity


SUPPORTED_MEDIA = (
    "document",
    "video",
    "photo",
    "audio",
    "voice",
    "animation",
    "video_note",
)


def serialize_entities(entities):
    return [
        entity.model_dump(mode="json", exclude_none=True)
        for entity in (entities or [])
    ]


def deserialize_entities(entities):
    return [MessageEntity.model_validate(entity) for entity in (entities or [])]


def extract_material(message: Message):
    if message.text:
        return {
            "type": "text",
            "text": message.text,
            "entities": serialize_entities(message.entities),
        }

    for media_type in SUPPORTED_MEDIA:
        media = getattr(message, media_type, None)
        if not media:
            continue
        if media_type == "photo":
            media = media[-1]
        return {
            "type": media_type,
            "file_id": media.file_id,
            "caption": message.caption or "",
            "caption_entities": serialize_entities(message.caption_entities),
        }
    return None


async def send_material(bot: Bot, chat_id: int, material: dict):
    media_type = material["type"]
    if media_type == "text":
        return await bot.send_message(
            chat_id=chat_id,
            text=material["text"],
            entities=deserialize_entities(material.get("entities")),
            parse_mode=None,
        )

    if media_type not in SUPPORTED_MEDIA:
        raise ValueError("Unsupported material type")
    if media_type == "video_note":
        return await bot.send_video_note(
            chat_id=chat_id,
            video_note=material["file_id"],
        )

    send_method = getattr(bot, f"send_{media_type}")
    return await send_method(
        chat_id=chat_id,
        **{media_type: material["file_id"]},
        caption=material.get("caption") or None,
        caption_entities=deserialize_entities(
            material.get("caption_entities")
        ),
        parse_mode=None,
    )
