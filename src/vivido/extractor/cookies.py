import os


def find_cookie_file() -> str | None:
    """Ищет файл cookies.txt в стандартных путях проекта и контейнера."""
    base_dir = os.path.dirname(os.path.dirname(__file__))
    cookie_paths = [
        "src/vivido/cookies/cookies.txt",
        "/app/src/vivido/cookies/cookies.txt",
        "cookies/cookies.txt",
        "/app/cookies/cookies.txt",
        os.path.join(base_dir, "cookies", "cookies.txt"),
        "src/vivido/cookies.txt",
        "/app/src/vivido/cookies.txt",
        "cookies.txt",
        "/app/cookies.txt",
        os.path.join(base_dir, "cookies.txt"),
    ]
    return next((p for p in cookie_paths if os.path.exists(p)), None)
