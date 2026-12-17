"""Provider-neutral structured workout schema."""
from __future__ import annotations

from typing import Literal
from pydantic import BaseModel, ConfigDict, Field, model_validator


Sport = Literal["running", "cycling", "swimming", "walking", "strength", "other"]
DurationType = Literal["time", "distance", "open", "repetitions", "reps"]
TargetType = Literal["none", "pace", "speed", "heart_rate", "cadence", "power", "power_zone", "swim_css_offset"]


class WorkoutTarget(BaseModel):
    model_config = ConfigDict(extra="forbid")
    type: TargetType = "none"
    minimum: float | None = Field(default=None, allow_inf_nan=False)
    maximum: float | None = Field(default=None, allow_inf_nan=False)
    unit: str | None = None
    zone_number: int | None = Field(default=None, ge=1, le=7)
    offset_seconds: float | None = Field(default=None, allow_inf_nan=False)

    @model_validator(mode="after")
    def valid_bounds(self):
        if (self.minimum is None) != (self.maximum is None):
            raise ValueError("Target minimum and maximum must be supplied together.")
        if self.minimum is not None and self.minimum > self.maximum:
            raise ValueError("Target minimum cannot exceed maximum.")
        if self.zone_number is not None and self.type not in {"heart_rate", "power_zone"}:
            raise ValueError("zone_number is only valid for heart-rate or cycling power zones.")
        if self.type == "heart_rate" and self.zone_number is not None and self.minimum is not None:
            raise ValueError("Use either a named HR zone or a custom BPM range, not both.")
        if self.type == "heart_rate" and self.zone_number is None and self.minimum is None:
            raise ValueError("Heart-rate targets require a named zone or custom BPM range.")
        if self.type == "power_zone" and self.minimum is not None:
            raise ValueError("Use a named power zone or an absolute watt range, not both.")
        if self.type == "power_zone" and self.zone_number is None:
            raise ValueError("Cycling power zone targets require zone_number 1–7.")
        if self.type in {"pace", "speed", "power"} and self.minimum is None:
            raise ValueError(f"{self.type} targets require minimum and maximum values.")
        if self.type == "none" and (
            self.minimum is not None or self.zone_number is not None or self.offset_seconds is not None
        ):
            raise ValueError("No-target steps cannot include target values.")
        if self.type == "swim_css_offset":
            if self.offset_seconds is None or self.minimum is not None or self.maximum is not None or self.zone_number is not None:
                raise ValueError("Swim CSS targets require only offset_seconds.")
        elif self.offset_seconds is not None:
            raise ValueError("offset_seconds is only valid for swim CSS targets.")
        if self.type == "speed" and self.unit != "mps":
            raise ValueError("Speed targets require unit='mps'.")
        if self.type == "pace" and self.minimum is not None and min(self.minimum, self.maximum) <= 0:
            raise ValueError("Pace target values must be positive.")
        if self.type == "speed" and self.minimum is not None and min(self.minimum, self.maximum) <= 0:
            raise ValueError("Speed target values must be positive.")
        if self.type == "heart_rate" and self.minimum is not None and min(self.minimum, self.maximum) <= 0:
            raise ValueError("Heart-rate target values must be positive.")
        if self.type == "power" and self.minimum is not None and min(self.minimum, self.maximum) < 0:
            raise ValueError("Power target values cannot be negative.")
        if self.type == "power" and self.unit != "watts":
            raise ValueError("Power targets require unit='watts'.")
        if self.type == "cadence" and self.unit not in {"rpm", "steps_per_minute"}:
            raise ValueError("Cadence targets require unit='rpm' or 'steps_per_minute'.")
        if self.type == "cadence" and self.minimum is not None and min(self.minimum, self.maximum) <= 0:
            raise ValueError("Cadence target values must be positive.")
        if self.type == "power_zone" and self.unit not in {None, "zone"}:
            raise ValueError("Power zone targets use zone_number, not a physical unit.")
        if self.type == "heart_rate" and self.unit not in {None, "bpm"}:
            raise ValueError("Heart-rate targets require unit='bpm'.")
        if self.type == "pace" and self.unit not in {"seconds_per_km", "seconds_per_100m"}:
            raise ValueError("Pace targets require seconds_per_km or seconds_per_100m.")
        if self.type == "heart_rate" and self.zone_number is not None and self.zone_number > 5:
            raise ValueError("Heart-rate zones must be between 1 and 5.")
        return self


class WorkoutStep(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    name_is_placeholder: bool = False
    intensity: Literal["warmup", "easy", "steady", "tempo", "threshold", "vo2max",
                       "recovery", "cooldown", "interval", "rest", "strength", "unknown"] = "easy"
    duration_type: DurationType
    preferred_end_condition_unit: dict | None = None
    duration_value: float | None = Field(default=None, gt=0, allow_inf_nan=False)
    target: WorkoutTarget = Field(default_factory=WorkoutTarget)
    steps: list["WorkoutStep"] = Field(default_factory=list, max_length=100)
    repetitions: int | None = Field(default=None, ge=2, le=100)
    # Garmin repeat-group controls; preserve these when editing an existing group.
    skip_last_rest_step: bool | None = False
    smart_repeat: bool | None = False
    exercise_category: str | None = Field(default=None, max_length=64)
    exercise_name: str | None = Field(default=None, max_length=100)
    weight_value: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    weight_unit: str | None = None

    @model_validator(mode="after")
    def valid_duration_and_repeat(self):
        if self.duration_type == "open" and self.duration_value is not None:
            raise ValueError("Open steps cannot specify a duration value.")
        if self.duration_type == "repetitions" and self.repetitions is None:
            raise ValueError("Repeat groups require a repetitions count.")
        if self.repetitions is not None and (not self.steps or self.duration_type != "repetitions"):
            raise ValueError("Repeat groups require nested steps and duration_type='repetitions'.")
        if self.repetitions is None and (self.skip_last_rest_step or self.smart_repeat):
            raise ValueError("Repeat-group flags can only be used with repetitions.")
        if self.repetitions is not None and (
            self.duration_value is not None or self.exercise_name or self.exercise_category
            or self.weight_value is not None or self.target.type != "none"
        ):
            raise ValueError("Repeat groups cannot carry their own duration, target or exercise metadata.")
        if self.steps and self.repetitions is None:
            raise ValueError("Nested steps must be represented as a repeat group with repetitions.")
        if self.duration_type not in {"open", "repetitions"} and self.duration_value is None:
            raise ValueError("Timed, distance and repetition steps require a duration value.")
        if self.duration_type == "time" and self.duration_value is not None and self.duration_value > 86400:
            raise ValueError("A single time-based workout step cannot exceed 24 hours.")
        if self.duration_type == "distance" and self.duration_value is not None and self.duration_value > 1000000:
            raise ValueError("A single distance-based workout step cannot exceed 1,000 km.")
        if self.duration_type == "reps" and self.duration_value is not None:
            if not float(self.duration_value).is_integer() or not 1 <= self.duration_value <= 1000:
                raise ValueError("Strength repetition counts must be whole numbers from 1 to 1,000.")
        if self.exercise_name and not self.exercise_category:
            raise ValueError("Strength exercise names require an exercise category.")
        if self.duration_type == "reps" and self.intensity != "strength":
            raise ValueError("Repetition-count steps must use intensity='strength'.")
        if self.weight_value is not None and self.weight_unit not in {None, "kilogram"}:
            raise ValueError("Strength weight_unit currently supports only 'kilogram'.")
        if self.weight_unit is not None and self.weight_unit != "kilogram":
            raise ValueError("Strength weight_unit currently supports only 'kilogram'.")
        if self.weight_unit is not None and self.weight_value is None:
            raise ValueError("weight_unit requires weight_value.")
        return self


class StructuredWorkout(BaseModel):
    model_config = ConfigDict(extra="forbid")
    name: str = Field(min_length=1, max_length=100)
    description: str | None = Field(default=None, max_length=1000)
    sport: Sport
    steps: list[WorkoutStep] = Field(min_length=1, max_length=200)
    estimated_duration_seconds: int | None = Field(default=None, ge=0)
    estimated_distance_meters: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    metadata: dict = Field(default_factory=dict)

    @model_validator(mode="after")
    def validate_sport_specific_steps(self):
        total_steps = 0
        def walk(steps, depth=0):
            nonlocal total_steps
            if depth > 4:
                raise ValueError("Workout repeat groups cannot be nested more than four levels.")
            for step in steps:
                total_steps += 1
                if total_steps > 500:
                    raise ValueError("A workout cannot contain more than 500 total steps.")
                yield step
                yield from walk(step.steps, depth + 1)
        for step in walk(self.steps):
            # Garmin may attach category/exerciseName metadata to ordinary sport
            # steps (for example RUN/RUN). These fields are descriptive metadata,
            # not proof that the step is a strength exercise. Reps and weights
            # remain strength-only.
            if (step.duration_type == "reps" or step.weight_value is not None) and self.sport != "strength":
                raise ValueError("Repetition-count and weight steps require sport='strength'.")
            if step.target.type == "power_zone" and self.sport != "cycling":
                raise ValueError("Power zones are only supported for cycling workouts.")
            if step.target.type == "power" and self.sport != "cycling":
                raise ValueError("Absolute power targets are only supported for cycling workouts.")
            if step.target.type == "pace" and self.sport not in {"running", "walking", "swimming"}:
                raise ValueError("Pace targets are currently mapped for running and swimming only.")
            if step.target.type == "speed" and self.sport not in {"running", "cycling"}:
                raise ValueError("Speed targets are currently mapped for running and cycling only.")
            if step.target.type == "cadence" and self.sport not in {"running", "cycling"}:
                raise ValueError("Cadence targets are currently mapped for running and cycling only.")
            if step.target.type == "cadence":
                expected = "steps_per_minute" if self.sport == "running" else "rpm"
                if step.target.unit != expected:
                    raise ValueError(f"{self.sport} cadence targets require unit='{expected}'.")
            if step.target.type == "swim_css_offset" and self.sport != "swimming":
                raise ValueError("Swim CSS-offset targets are only supported for swimming workouts.")
        return self
