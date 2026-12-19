PRAGMA foreign_keys = ON;

CREATE TABLE IF NOT EXISTS farmers (
    farmer_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    mobile TEXT UNIQUE NOT NULL,
    pin TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    aadhaar_ref TEXT,
    aadhaar_masked TEXT NOT NULL DEFAULT '',
    kyc_status TEXT NOT NULL DEFAULT 'Not Verified',
    kyc_verified_at TEXT,
    mobile_verified INTEGER NOT NULL DEFAULT 0,
    state TEXT NOT NULL DEFAULT 'Karnataka',
    district TEXT NOT NULL DEFAULT '',
    taluka TEXT NOT NULL DEFAULT '',
    village TEXT NOT NULL DEFAULT '',
    bank_account_name TEXT NOT NULL DEFAULT '',
    bank_account_number TEXT NOT NULL DEFAULT '',
    bank_ifsc TEXT NOT NULL DEFAULT '',
    bank_name TEXT NOT NULL DEFAULT '',
    upi_id TEXT NOT NULL DEFAULT ''
);

CREATE UNIQUE INDEX IF NOT EXISTS idx_farmers_aadhaar_ref_unique
    ON farmers(aadhaar_ref);

CREATE TABLE IF NOT EXISTS staff_users (
    staff_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    pin TEXT NOT NULL,
    centre TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS admin_users (
    admin_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    pin TEXT NOT NULL,
    is_super_admin INTEGER NOT NULL DEFAULT 0,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crops (
    crop_id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT UNIQUE NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS crop_rates (
    crop TEXT PRIMARY KEY,
    rate_per_q REAL NOT NULL DEFAULT 0,
    market_rate_per_q REAL NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS eligibility_rules (
    rule_id INTEGER PRIMARY KEY AUTOINCREMENT,
    crop TEXT NOT NULL,
    season TEXT NOT NULL,
    start_date TEXT NOT NULL,
    end_date TEXT NOT NULL,
    max_quantity REAL NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS surveys (
    survey_number TEXT PRIMARY KEY,
    farmer_id TEXT NOT NULL,
    crop TEXT NOT NULL,
    land_area REAL NOT NULL,
    created_at TEXT NOT NULL,
    FOREIGN KEY(farmer_id) REFERENCES farmers(farmer_id)
);

CREATE TABLE IF NOT EXISTS centres (
    centre_code TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    state TEXT NOT NULL DEFAULT 'Karnataka',
    district TEXT NOT NULL DEFAULT '',
    taluka TEXT NOT NULL DEFAULT '',
    village TEXT NOT NULL DEFAULT '',
    latitude REAL NOT NULL DEFAULT 0,
    longitude REAL NOT NULL DEFAULT 0,
    daily_capacity REAL NOT NULL DEFAULT 0,
    processing_capacity REAL NOT NULL DEFAULT 0,
    operating_start TEXT NOT NULL DEFAULT '09:00',
    operating_end TEXT NOT NULL DEFAULT '17:00',
    status TEXT NOT NULL DEFAULT 'Open',
    active INTEGER NOT NULL DEFAULT 1,
    accepted_crops TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS centre_dates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    centre_code TEXT NOT NULL,
    booking_date TEXT NOT NULL,
    capacity_override REAL,
    open INTEGER NOT NULL DEFAULT 1,
    UNIQUE(centre_code, booking_date),
    FOREIGN KEY(centre_code) REFERENCES centres(centre_code)
);

CREATE TABLE IF NOT EXISTS slots (
    slot_id INTEGER PRIMARY KEY AUTOINCREMENT,
    centre_code TEXT NOT NULL,
    slot_label TEXT NOT NULL,
    start_time TEXT NOT NULL,
    end_time TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    UNIQUE(centre_code, slot_label),
    FOREIGN KEY(centre_code) REFERENCES centres(centre_code)
);

CREATE TABLE IF NOT EXISTS bookings (
    token TEXT PRIMARY KEY,
    farmer_id TEXT NOT NULL,
    centre_code TEXT NOT NULL,
    crop TEXT NOT NULL,
    booking_date TEXT NOT NULL,
    slot TEXT NOT NULL,
    quantity REAL NOT NULL,
    queue_position INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'Confirmed',
    procurement_status TEXT NOT NULL DEFAULT 'Slot Booked',
    arrived_at TEXT,
    weighing_started_at TEXT,
    completed_at TEXT,
    declared_quantity REAL NOT NULL,
    weighed_quantity REAL NOT NULL DEFAULT 0,
    accepted_quantity REAL NOT NULL DEFAULT 0,
    quality_status TEXT NOT NULL DEFAULT 'Pending',
    quality_grade TEXT NOT NULL DEFAULT '',
    moisture REAL,
    quality_reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL,
    FOREIGN KEY(farmer_id) REFERENCES farmers(farmer_id),
    FOREIGN KEY(centre_code) REFERENCES centres(centre_code)
);

CREATE TABLE IF NOT EXISTS payments (
    token TEXT PRIMARY KEY,
    procurement_id TEXT NOT NULL,
    accepted_quantity REAL NOT NULL DEFAULT 0,
    rate_per_q REAL NOT NULL DEFAULT 0,
    amount REAL NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'Pending',
    reference TEXT NOT NULL DEFAULT '',
    credited_by TEXT NOT NULL DEFAULT '',
    credited_at TEXT,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(token) REFERENCES bookings(token)
);

CREATE TABLE IF NOT EXISTS vehicles (
    vehicle_id TEXT PRIMARY KEY,
    vehicle_number TEXT UNIQUE NOT NULL,
    available INTEGER NOT NULL DEFAULT 1,
    rate_per_km REAL NOT NULL DEFAULT 100,
    created_at TEXT NOT NULL,
    max_load_q REAL NOT NULL DEFAULT 50,
    active INTEGER NOT NULL DEFAULT 1
);

CREATE TABLE IF NOT EXISTS vehicle_bookings (
    vehicle_booking_id TEXT PRIMARY KEY,
    farmer_id TEXT NOT NULL,
    booking_token TEXT,
    distance REAL NOT NULL,
    vehicle_id TEXT,
    vehicle_number TEXT,
    vehicle_fee REAL NOT NULL DEFAULT 0,
    quantity_q REAL NOT NULL DEFAULT 0,
    centre_code TEXT NOT NULL DEFAULT '',
    farmer_latitude REAL,
    farmer_longitude REAL,
    status TEXT NOT NULL DEFAULT 'Allotted',
    released_at TEXT,
    created_at TEXT NOT NULL,
    FOREIGN KEY(farmer_id) REFERENCES farmers(farmer_id),
    FOREIGN KEY(vehicle_id) REFERENCES vehicles(vehicle_id)
);

CREATE TABLE IF NOT EXISTS delays (
    token TEXT PRIMARY KEY,
    delay TEXT NOT NULL,
    decision TEXT NOT NULL,
    status TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    FOREIGN KEY(token) REFERENCES bookings(token)
);

CREATE TABLE IF NOT EXISTS announcements (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    audience TEXT NOT NULL DEFAULT 'all',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS disruptions (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    centre_code TEXT NOT NULL,
    reason TEXT NOT NULL,
    message TEXT NOT NULL DEFAULT '',
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    resolved_at TEXT,
    FOREIGN KEY(centre_code) REFERENCES centres(centre_code)
);

CREATE TABLE IF NOT EXISTS centre_updates (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    centre_code TEXT NOT NULL,
    title TEXT NOT NULL,
    message TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL,
    FOREIGN KEY(centre_code) REFERENCES centres(centre_code)
);

CREATE TABLE IF NOT EXISTS system_settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS holidays (
    holiday_date TEXT PRIMARY KEY,
    reason TEXT NOT NULL DEFAULT '',
    created_by TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS otp_sessions (
    mobile TEXT PRIMARY KEY,
    otp_hash TEXT NOT NULL,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS ekyc_transactions (
    transaction_id TEXT PRIMARY KEY,
    aadhaar_ref TEXT NOT NULL,
    aadhaar_masked TEXT NOT NULL,
    mobile TEXT NOT NULL,
    otp_hash TEXT NOT NULL,
    verified INTEGER NOT NULL DEFAULT 0,
    verified_at TEXT,
    expires_at TEXT NOT NULL,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sms_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    token TEXT NOT NULL,
    staff_id TEXT NOT NULL,
    mobile TEXT NOT NULL,
    message TEXT NOT NULL,
    provider_sid TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'Sent',
    sent_at TEXT NOT NULL,
    FOREIGN KEY(token) REFERENCES bookings(token),
    FOREIGN KEY(staff_id) REFERENCES staff_users(staff_id)
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    actor_id TEXT NOT NULL,
    actor_role TEXT NOT NULL,
    action TEXT NOT NULL,
    entity TEXT NOT NULL,
    entity_id TEXT NOT NULL,
    old_value TEXT NOT NULL DEFAULT '',
    new_value TEXT NOT NULL DEFAULT '',
    centre_code TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_bookings_centre_date
    ON bookings(centre_code, booking_date);

CREATE INDEX IF NOT EXISTS idx_bookings_farmer
    ON bookings(farmer_id, created_at);

CREATE INDEX IF NOT EXISTS idx_surveys_farmer_crop
    ON surveys(farmer_id, crop);

CREATE INDEX IF NOT EXISTS idx_slots_centre
    ON slots(centre_code, active);

CREATE INDEX IF NOT EXISTS idx_vehicle_bookings_farmer
    ON vehicle_bookings(farmer_id, status);

CREATE INDEX IF NOT EXISTS idx_audit_created
    ON audit_logs(created_at DESC);

