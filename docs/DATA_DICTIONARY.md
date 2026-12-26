# BUSify: Data Dictionary & Database Schema

This document details the relational schemas, column constraints, privacy safeguards, and indices implemented in BUSify.

---

## 1. Entity Relationship Diagram (Conceptual)

```text
  ┌──────────────┐                 ┌────────────────────┐
  │    stops     │◀───[M:1]────────│   registrations    │
  │ stop_id (PK) │                 │  reg_id (PK)       │
  │ area_id      │                 │  student_hash      │
  └──────┬───────┘                 └────────────────────┘
         │
         │[1:M]
         ▼
  ┌──────────────┐                 ┌────────────────────┐
  │  demand_obs  │                 │      calendar      │
  │ obs_id (PK)  │                 │    date (PK)       │
  │ stop_id (FK) │                 │  is_holiday (bool) │
  │ date (FK)────┼─────────────────│  exam_flag (bool)  │
  └──────────────┘                 └────────────────────┘
                                              ▲
  ┌──────────────┐                            │
  │    buses     │                            │
  │ bus_id (PK)  │                            │
  │ seats (int)  │                            │
  └──────┬───────┘                            │
         │                                    │
         │[1:M]                               │
         ▼                                    │
  ┌──────────────┐                            │
  │    plans     │                            │
  │ plan_id (PK) │                            │
  │ bus_id (FK)  │                            │
  │ date ────────┼────────────────────────────┘
  │ route_json   │
  └──────────────┘
```

---

## 2. Table Specifications

### A. `stops`
Stores physical pickup points, geographic coordinates, and regional zone assignments.

| Column Name | Data Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `stop_id` | `VARCHAR(32)` | **PRIMARY KEY** | Unique stop identifier (e.g., `STOP-014`). |
| `name` | `VARCHAR(128)` | **NOT NULL** | Human-readable stop landmark (e.g., `Vengamedu Bus Shelter`). |
| `lat` | `FLOAT` | **NOT NULL** | WGS84 Latitude coordinate. |
| `lon` | `FLOAT` | **NOT NULL** | WGS84 Longitude coordinate. |
| `area_id` | `VARCHAR(32)` | **NOT NULL**, **INDEXED** | Assigned regional planning zone (e.g., `AREA-A`). |
| `sequence_order` | `INTEGER` | Default `0` | Default geographic sequence index within the zone. |

---

### B. `buses`
Catalog of college-owned transit fleet vehicles, capacities, and assigned driver metadata.

| Column Name | Data Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `bus_id` | `VARCHAR(32)` | **PRIMARY KEY**, **INDEXED** | Unique bus identification code (e.g., `BUS-01` to `BUS-50`). |
| `seats` | `INTEGER` | **NOT NULL**, Default `55` | Fixed seated capacity. |
| `default_area_id` | `VARCHAR(32)` | Nullable | Status-quo / default baseline area assignment. |
| `is_active` | `BOOLEAN` | Default `TRUE` | Fleet availability flag (accounts for maintenance). |
| `registration_no` | `VARCHAR(32)` | Nullable | Vehicle registration plate number (e.g., `TN 47 B 0124`). |
| `driver_name` | `VARCHAR(64)` | Nullable | Assigned primary driver name. |
| `driver_phone` | `VARCHAR(32)` | Nullable | Assigned driver contact phone number. |
| `depot_location` | `VARCHAR(128)` | Nullable | Home depot parking location. |
| `route_name` | `VARCHAR(128)` | Nullable | Human-readable corridor/route label. |

---

### C. `registrations`
Official term registrations associating students with their requested pickup stop.
Unique constraint: `uq_registrations_student_year` on (`student_hash`, `academic_year`).

| Column Name | Data Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `reg_id` | `INTEGER` | **PRIMARY KEY**, Auto-inc | Record surrogate key. |
| `student_hash` | `VARCHAR(64)` | **NOT NULL**, **INDEXED** | Deterministic HMAC-SHA256 digest of student ID (PII anonymized). |
| `stop_id` | `VARCHAR(32)` | **FOREIGN KEY** (`stops.stop_id`) | Designated primary boarding stop. |
| `academic_year` | `VARCHAR(16)` | Default `'2025-2026'` | Registration term. |

---

### D. `calendar`
Institutional schedule, working days, examinations, and holidays influencing ridership.

| Column Name | Data Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `date` | `DATE` | **PRIMARY KEY** | Target calendar date (`YYYY-MM-DD`). |
| `day_of_week` | `INTEGER` | `0` (Mon) to `6` (Sun) | Standard ISO weekday integer. |
| `is_holiday` | `BOOLEAN` | **NOT NULL**, Default `FALSE` | Holiday flag (zero ridership expected). |
| `exam_flag` | `BOOLEAN` | **NOT NULL**, Default `FALSE` | Exam period flag (causes temporal ridership surge). |
| `first_class_time` | `VARCHAR(8)` | Default `'08:30'` | Morning arrival deadline at college campus. |

---

### E. `demand_obs`
Historical passenger boarding counts used for training the LightGBM forecasting model.
Unique constraint: `uq_demand_obs_stop_date_slot` on (`stop_id`, `date`, `slot`).

| Column Name | Data Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `obs_id` | `INTEGER` | **PRIMARY KEY**, Auto-inc | Observation surrogate key. |
| `stop_id` | `VARCHAR(32)` | **FOREIGN KEY** (`stops.stop_id`), **INDEXED** | Stop observed. |
| `date` | `DATE` | **FOREIGN KEY** (`calendar.date`) | Observation date. |
| `slot` | `VARCHAR(16)` | Default `'morning'` | Time window (`morning`, `evening`). |
| `riders` | `INTEGER` | **NOT NULL** | Actual boarding count. |
| `source` | `VARCHAR(32)` | Default `'field_count'` | Data origin (`attendance`, `field_count`, `survey`). |

---

### F. `plans`
Optimized dispatch solutions generated by the fleet allocation and routing solvers.
Unique constraint: `uq_plans_date_slot_bus` on (`date`, `slot`, `bus_id`).

| Column Name | Data Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `plan_id` | `INTEGER` | **PRIMARY KEY**, Auto-inc | Unique plan surrogate key. |
| `date` | `VARCHAR(10)` | **NOT NULL**, **INDEXED** | Plan execution date (`YYYY-MM-DD`). |
| `slot` | `VARCHAR(16)` | **NOT NULL**, Default `'morning'` | Dispatch slot. |
| `bus_id` | `VARCHAR(32)` | **FOREIGN KEY** (`buses.bus_id`), **NOT NULL** | Assigned vehicle. |
| `area_id` | `VARCHAR(32)` | **NOT NULL** | Assigned regional zone. |
| `scenario` | `VARCHAR(32)` | Nullable, Default `'REGULAR'` | Academic scenario (`REGULAR`, `RAINY_MONDAY`, etc.). |
| `status` | `VARCHAR(32)` | Nullable, Default `'APPROVED'` | Dispatch status (`APPROVED`, `ARCHIVED`). |
| `total_riders` | `INTEGER` | Nullable, Default `0` | Scheduled passengers on this vehicle. |
| `approved_by` | `VARCHAR(100)` | Nullable | Username/subject that approved the dispatch plan. |
| `route_json` | `TEXT` / `JSON` | **NOT NULL** | Ordered stop IDs, arrival timestamps, and total km. |
| `created_at` | `TIMESTAMP` | Timezone-aware UTC | Generation timestamp. |

---

### G. `institutions`
Persisted college campus anchors and depot configurations.

| Column Name | Data Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `id` | `INTEGER` | **PRIMARY KEY**, Auto-inc | Institution surrogate key. |
| `name` | `VARCHAR(256)` | **NOT NULL** | Full college or university name. |
| `short_name` | `VARCHAR(64)` | Nullable | Short display abbreviation (e.g. `VSB Karur`). |
| `campus_code` | `VARCHAR(32)` | Nullable | Unique campus code. |
| `city` | `VARCHAR(128)` | Nullable | City or municipality. |
| `district` | `VARCHAR(128)` | Nullable | Administrative district. |
| `state` | `VARCHAR(128)` | Default `'Tamil Nadu'` | State or province. |
| `campus_lat` | `FLOAT` | **NOT NULL** | Campus depot GPS latitude. |
| `campus_lng` | `FLOAT` | **NOT NULL** | Campus depot GPS longitude. |
| `total_fleet_size` | `INTEGER` | Default `50` | Total available buses in fleet. |
| `default_capacity` | `INTEGER` | Default `55` | Standard vehicle seating capacity. |
| `is_active` | `BOOLEAN` | Default `False` | Whether this is the currently active campus. |
| `created_at` | `TIMESTAMP` | Auto-timestamp | Registration timestamp. |

---

### H. `student_attendance`
Persistent daily travel opt-in / opt-out preferences per student per date.
Unique constraint: `uq_student_date` on (`student_roll_hash`, `travel_date`).

| Column Name | Data Type | Constraints | Description |
| :--- | :--- | :--- | :--- |
| `id` | `VARCHAR(64)` | **PRIMARY KEY** | Deterministic digest key (`SHA256(roll:date)` — note: planned migration to keyed HMAC/UUID). |
| `student_roll_hash` | `VARCHAR(64)` | **NOT NULL**, **INDEXED** | Anonymized HMAC-SHA256 digest of student roll number. |
| `travel_date` | `DATE` | **NOT NULL**, **INDEXED** | Calendar date this preference applies to (`YYYY-MM-DD`). |
| `traveling_today` | `BOOLEAN` | **NOT NULL**, Default `TRUE` | `TRUE` = confirmed traveling; `FALSE` = opted out / absent. |
| `updated_at` | `TIMESTAMP` | Timezone-aware, server default/onupdate | Last modification timestamp. |
