from pydantic_settings import BaseSettings, SettingsConfigDict

class Settings(BaseSettings):
    app_name: str = "ЦЕНОПАД WB/OZON"
    database_url: str
    timezone: str = "Europe/Moscow"
    admin_secret: str = "CHANGE_ME"
    
    # Настройки платформы MAX
    max_bot_token: str = ""
    max_webhook_secret: str = ""
    max_webhook_url: str = ""
    max_test_chat_id: str = ""
    max_admin_user_id: int | None = None
    mini_app_url: str = ""
    
    # Настройки для бесплатного хостинга фото (ImgBB)
    imgbb_api_key: str = ""
    
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

settings = Settings()