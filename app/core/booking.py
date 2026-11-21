from pydantic import BaseModel, Field, model_validator


class BookingRules(BaseModel):
    enabled: bool = False
    start_hour: int = Field(default=8, ge=0, le=23)
    end_hour: int = Field(default=17, ge=1, le=24)
    visit_minutes: int = Field(default=60, ge=15, le=480)
    notice_minutes: int = Field(default=120, ge=0, le=43200)

    @model_validator(mode="after")
    def valid_hours(self):
        if self.start_hour >= self.end_hour:
            raise ValueError("Booking hours must not cross midnight")
        return self
