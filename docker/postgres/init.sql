-- Runs once, when the Postgres volume is first created. The test suite uses its own
-- database so its committed fixtures never touch the demo data.
CREATE DATABASE failclosed_test;
