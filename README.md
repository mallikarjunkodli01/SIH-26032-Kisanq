# KisanQ — Smart Crop Procurement Coordination System

KisanQ is a full-stack crop procurement coordination platform connecting **Farmers**, **Procurement Centre Staff**, and **Government/Main Administrators**.

## Architecture

- `database/` — SQLite schema (`schema.sql`), connection/migration & auto-restore helper (`db.py`), starter seeder (`seed.py`), All-India LGD builder (`build_locations_db.py`), and compressed All-India LGD directory chunks (`india_locations_parts/`).
- `backend/` — FastAPI backend (`main.py`, `core.py`, `auth.py`) with role-scoped routers (`routers/public_auth.py`, `routers/farmer.py`, `routers/staff.py`, `routers/admin.py`, `routers/ivr.py`) and live API Monitor at `http://127.0.0.1:8000/`.
- `frontend/` — React + Vite SPA (`src/App.jsx`, `components/farmer/`, `components/staff/`, `components/admin/`, `components/common/`).

## Key Features

- **Public Home Page (No Login Required)**:
  - Live Procurement Centres Map + Centre Location Cards with Google Maps directions
  - Instant Slot Booking Token Status Lookup (`GET /public/track-token/{token}`)
  - Today's Mandi Market Price vs Government MSP Price comparison (`14 Indian MSP Crops`)
- **Farmer Portal**:
  - Aadhaar eKYC registration, OTP / Farmer ID login, Forgot PIN reset via OTP, Change PIN
  - Account & Bank Payout Details + 2-step Aadhaar Re-KYC
  - All-India State/UT -> District -> Sub-District/Taluka -> Village directory (`36 States/UTs`, `634 Districts`, `5,920 Talukas`, `6,19,346 Villages`)
  - Crop Eligibility, Nearby Centres, Capacity-aware Slot Booking, Printable Token & Payment Receipts, Direct Cancel Booking, Vehicle Transport, IVR Simulation
- **Centre Staff Portal**:
  - Live Queue, Arrival Verification, Weighing, Moisture/Grade Quality Check, Procurement Completion, Centre Capacity & Slot Management, Vehicles, Delay/No-Show handling, Disruptions & SMS Logs
- **Admin Portal**:
  - 3-tier Access Control (Main Admin, Sub-Admins, Centre Staff, Farmers) with Activate/Deactivate, Edit/PIN Reset, and Permanent DB Delete
  - Crop & Market/Gov MSP Price management, Date-wise Centre Capacity/Closure Overrides, Holidays, Payments Authorization, Search & CSV Exports, Audit Logs & Alerts
- **Multilingual UI**: English, ಕನ್ನಡ, and हिन्दी support (Google Translate + offline fallback dictionary).

## Quick Setup

### 1. Environment files
Copy `.env.example` to `.env` if needed:
- `frontend/.env` (`VITE_GOOGLE_MAPS_API_KEY`, `VITE_API_BASE_URL`)
- `backend/.env` (`KISANQ_JWT_SECRET`, optional Twilio keys)

### 2. Backend
```powershell
cd backend
pip install -r requirements.txt
python -m uvicorn main:app --reload --host 127.0.0.1 --port 8000
```
On first run, `database/db.py` automatically extracts `database/india_locations.db` from `database/india_locations_parts/` and initializes `database/kisanq.db` with Main Admin (`ADMIN001` / `admin123`) and the 14 Indian MSP crops + rates.

### 3. Frontend
```powershell
cd frontend
npm install
npm run dev
```

## Pushing Safely to GitHub
Every file tracked in Git is under **15 MB** (well below GitHub's 100 MB file limit). Heavy runtime artifacts (`node_modules/`, `india_locations.db`, `kisanq.db`, `.env`, `*.zip`) are already excluded in `.gitignore`.

```powershell
git init
git add .
git commit -m "Initial KisanQ project"
git branch -M main
git remote add origin https://github.com/<username>/<repo>.git
git push -u origin main
```
