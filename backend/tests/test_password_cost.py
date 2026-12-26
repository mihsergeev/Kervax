"""conftest.py удешевляет bcrypt для тестов: рабочая стоимость панели проверяется здесь."""
from app import security


def test_passwords_are_hashed_with_the_usual_cost(usual_password_cost):
    assert security.hash_password("testpass-2026").startswith("$2b$12$")
