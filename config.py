import os

from dotenv import load_dotenv

load_dotenv()

DB_URL = os.getenv('DB')

TOKEN = os.getenv('BOT_TOKEN')

YOOKASSA_SHOP_ID = os.getenv('YOOKASSA_SHOP_ID')

YOOKASSA_SECRET = os.getenv('YOOKASSA_SECRET_KEY')

PAYMENT_AMOUNT = os.getenv('PAYMENT_AMOUNT')

# Публичная оферта
OFFER_URL = "https://docs.google.com/document/d/1rkKrhXcQtj0XhCo51cxJ_y4Dkic6Po8YBJofVckG2fA/edit?usp=drivesdk"

# Согласие на обработку персональных данных
PERSONAL_DATA_CONSENT_URL = "https://docs.google.com/document/d/1ID2NEFT7d4rxd27FtZOol2ARwRwH4J9O5400u1fs3CA/edit?usp=drivesdk"

# Политика обработки персональных данных
PRIVACY_POLICY_URL = "https://docs.google.com/document/d/1lyP1-tnLSjPQ2CgoP-G1Ys1LZxE2j5A9YofQB1Qtn4w/edit?usp=sharing"
