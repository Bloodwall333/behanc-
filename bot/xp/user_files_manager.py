"""Count media shared to the monitored group without downloading private files."""

def media_type(message):
    for name in ('photo', 'video', 'audio', 'voice', 'document', 'animation', 'video_note'):
        if getattr(message, name, None):
            return name
    return None
