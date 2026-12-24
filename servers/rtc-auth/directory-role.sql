-- 用户目录（rtc-auth 的 /v1/users）用的只读数据库账号：只能读下面几列，读不到密码、令牌和聊天内容。
-- 由 docker compose 的 directory-role 服务在 Synapse 建好表之后执行，可重复执行。
SELECT 'CREATE ROLE directory LOGIN' WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = 'directory') \gexec
ALTER ROLE directory WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE CONNECTION LIMIT 5 PASSWORD :'pw';
GRANT SELECT (name, deactivated, is_guest, locked, suspended) ON users TO directory;
GRANT SELECT (full_user_id, displayname) ON profiles TO directory;
