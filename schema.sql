-- Global registry tables (`shop` and `user`).
-- Each shop gets its own 13 dedicated tables created automatically when registered:
--   shop_<id>_product, shop_<id>_bill, shop_<id>_bill_item,
--   shop_<id>_purchase, shop_<id>_purchase_item, shop_<id>_expense,
--   shop_<id>_customer, shop_<id>_customer_payment,
--   shop_<id>_supplier, shop_<id>_supplier_payment,
--   shop_<id>_bill_return, shop_<id>_bill_return_item, shop_<id>_stock_log

CREATE DATABASE IF NOT EXISTS shopbilling CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
USE shopbilling;

CREATE TABLE IF NOT EXISTS shop (
  id INT AUTO_INCREMENT PRIMARY KEY,
  name VARCHAR(120) NOT NULL,
  db_key VARCHAR(64) NOT NULL DEFAULT '',
  owner_name VARCHAR(100) NOT NULL DEFAULT '',
  owner_email VARCHAR(120) NOT NULL DEFAULT '',
  admin_user_id INT NULL,
  address VARCHAR(255) DEFAULT '',
  phone VARCHAR(20) DEFAULT '',
  bill_seq INT NOT NULL DEFAULT 0,
  purchase_seq INT NOT NULL DEFAULT 0,
  return_seq INT NOT NULL DEFAULT 0,
  created_at DATETIME DEFAULT CURRENT_TIMESTAMP
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS user (
  id INT AUTO_INCREMENT PRIMARY KEY,
  shop_id INT NOT NULL,
  shop_name VARCHAR(120) NOT NULL DEFAULT '',
  owner_name VARCHAR(100) NOT NULL DEFAULT '',
  name VARCHAR(100) NOT NULL,
  email VARCHAR(120) NOT NULL UNIQUE,
  password_hash VARCHAR(255) NOT NULL,
  role ENUM('admin', 'staff') NOT NULL DEFAULT 'staff',
  INDEX ix_user_shop_id (shop_id),
  FOREIGN KEY (shop_id) REFERENCES shop(id) ON DELETE CASCADE
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS verification_code (
  id INT AUTO_INCREMENT PRIMARY KEY,
  channel VARCHAR(10) NOT NULL,
  target VARCHAR(120) NOT NULL,
  code_hash VARCHAR(255) NOT NULL,
  attempts INT NOT NULL DEFAULT 0,
  expires_at DATETIME NOT NULL,
  created_at DATETIME NOT NULL DEFAULT CURRENT_TIMESTAMP,
  INDEX ix_verification_code_target (target)
) CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
