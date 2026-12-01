"""Folder faces: the same choice as the interface's faceFor (hash of the name, avoiding faces already in use)."""

FACES = ["happy", "sleepy", "surprised", "wink", "dizzy", "excited", "curious", "love"]


def face_for(name: str, used: list[str]) -> str:
    h = 0
    for ch in name:
        h = (h * 31 + ord(ch)) & 0xFFFFFFFF
    for k in range(len(FACES)):
        face = FACES[(h + k) % len(FACES)]
        if face not in used or len(used) >= len(FACES):
            return face
    return FACES[h % len(FACES)]
