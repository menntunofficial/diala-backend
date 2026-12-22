from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, EmailStr, Field


class LoginIn(BaseModel):
    email: str = Field(max_length=254)
    password: str = Field(min_length=1, max_length=128)
    totp_code: str | None = Field(None, max_length=20, description="TOTP or backup code when 2FA is on")
    client: Literal["web", "app"] = "web"
    device_id: str | None = Field(None, max_length=128, description="Android only (also X-Device-Id header)")
    model: str | None = Field(None, max_length=80)
    manufacturer: str | None = Field(None, max_length=80)
    android_version: str | None = Field(None, max_length=20)
    app_version: int | None = None
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"email": "owner@acmerealty.in", "password": "S3cure#Pass", "client": "web"},
        {"email": "ravi@acmerealty.in", "password": "S3cure#Pass", "client": "app", "device_id": "a1b2c3d4e5",
         "model": "Redmi Note 13", "manufacturer": "Xiaomi", "android_version": "14", "app_version": 12}]})


class RefreshIn(BaseModel):
    refresh_token: str = Field(min_length=10, max_length=200)
    model_config = ConfigDict(json_schema_extra={"examples": [{"refresh_token": "kJ8...xyz"}]})


class LogoutIn(BaseModel):
    refresh_token: str | None = None
    all_sessions: bool = False


class PasswordChangeIn(BaseModel):
    current_password: str = Field(max_length=128)
    new_password: str = Field(min_length=8, max_length=128)
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"current_password": "Tmp#4kd9Qa1Lm2", "new_password": "My-own-pass-2026"}]})


class TwoFAVerifyIn(BaseModel):
    code: str = Field(min_length=6, max_length=10)
    model_config = ConfigDict(json_schema_extra={"examples": [{"code": "123456"}]})


class DeviceRegisterIn(BaseModel):
    model: str | None = Field(None, max_length=80)
    manufacturer: str | None = Field(None, max_length=80)
    android_version: str | None = Field(None, max_length=20)
    app_version: int | None = None
    model_config = ConfigDict(json_schema_extra={"examples": [
        {"model": "Galaxy M34", "manufacturer": "Samsung", "android_version": "14", "app_version": 12}]})


class EmailField(BaseModel):
    email: EmailStr
