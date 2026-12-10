# Shop Billing & Inventory (HTML + CSS + JS + Flask + MySQL)

Flask serves both the API and the frontend (static/), so there is only ONE app to deploy.
Tables are created automatically on first start.

## Run locally
    python -m venv venv
    venv\Scripts\activate          (Windows)   |   source venv/bin/activate   (Mac/Linux)
    pip install -r requirements.txt
    copy .env.example .env         (then edit values)
    python app.py                  -> http://localhost:5000

MySQL: create the database first (`CREATE DATABASE shopbilling CHARACTER SET utf8mb4;`) and set
DATABASE_URL=mysql+pymysql://root:PASSWORD@localhost/shopbilling in .env.
If DATABASE_URL is empty, a local SQLite file is used (only for quick trial).

## Deploy on PythonAnywhere (free, includes MySQL, never sleeps)
1. Sign up at pythonanywhere.com (Beginner / free). Your username = USER below.
2. Databases tab: set a MySQL password, create database `shop`. Full name becomes `USER$shop`.
   Host is `USER.mysql.pythonanywhere-services.com`.
3. Bash console: get the code
       git clone https://github.com/<you>/<repo>.git shop && cd shop
   (or upload the zip in Files tab and run `unzip`).
4. Virtualenv:
       mkvirtualenv shopenv --python=python3.10
       pip install -r requirements.txt
5. Create `.env` in the project folder (nano .env):
       SECRET_KEY=<long random text>
       DATABASE_URL=mysql+pymysql://USER:DBPASSWORD@USER.mysql.pythonanywhere-services.com/USER$shop
       SHOP_NAME=Your Shop Name
       SHOP_ADDRESS=Address | Phone
6. Web tab -> Add a new web app -> Manual configuration -> same Python version as step 4.
   - Source code: /home/USER/shop
   - Virtualenv: /home/USER/.virtualenvs/shopenv
   - Open the WSGI configuration file, delete everything and put:
         import sys
         path = '/home/USER/shop'
         if path not in sys.path:
             sys.path.insert(0, path)
         from app import app as application
   - (Optional, faster) Static files: URL /static/  ->  /home/USER/shop/static
7. Click Reload. Open https://USER.pythonanywhere.com and create the admin account.

Update later: `cd shop && git pull`, then Reload on the Web tab.
Free apps must be extended with the "Run until..." button on the Web tab now and then (email reminder comes).

## Deploy on Render instead (needs an external MySQL, e.g. Aiven)
Build: `pip install -r requirements.txt`   Start: `gunicorn app:app`
Env vars: SECRET_KEY, DATABASE_URL, SHOP_NAME, SHOP_ADDRESS. Free instance sleeps after 15 min idle.
