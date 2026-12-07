ShopKart - run on Windows (PowerShell, inside this folder)

  python -m venv venv
  venv\Scripts\Activate.ps1
  pip install -r requirements.txt
  python app.py

Open http://127.0.0.1:5000
Admin login: admin@shop.com / admin123  (change before going online!)
Coupons to try: WELCOME10 (10% off), SAVE20 (20% off)

ONLINE PAYMENTS (Razorpay test mode) - in the same PowerShell window, before python app.py:
  $env:RAZORPAY_KEY_ID="rzp_test_xxxxxxxx"
  $env:RAZORPAY_KEY_SECRET="your_test_secret"
  python app.py
Without keys the shop still works with cash on delivery.
- ONLINE: set ADMIN_PASSWORD and SECRET_KEY before the first start (see steps in chat)
