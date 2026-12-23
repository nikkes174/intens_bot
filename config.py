import os

from dotenv import load_dotenv

load_dotenv()

DB_URL = os.getenv('DB')

TOKEN = os.getenv('BOT_TOKEN')

YOOKASSA_SHOP_ID = os.getenv('YOOKASSA_SHOP_ID')

YOOKASSA_SECRET = os.getenv('YOOKASSA_SECRET_KEY')

PAYMENT_AMOUNT = os.getenv('PAYMENT_AMOUNT')

FIRST_FREE = os.getenv('FIRST_FREE')

# Публичная оферта
OFFER_URL = "https://drive.google.com/file/d/1irQdEarHiiawfihKLrKiUYQ5F3oBGLM0/view"

# Согласие на обработку персональных данных
PERSONAL_DATA_CONSENT_URL = "https://drive.google.com/file/d/19mj5_JjmIOpHbg1jXzdD7g31HSYMEDz4/view"

# Политика обработки персональных данных
PRIVACY_POLICY_URL = "https://drive.google.com/file/d/19mj5_JjmIOpHbg1jXzdD7g31HSYMEDz4/view"
