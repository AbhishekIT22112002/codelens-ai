output "address" {
  description = "Instance hostname (no port)."
  value       = aws_db_instance.this.address
}

output "port" {
  description = "Instance port."
  value       = aws_db_instance.this.port
}

output "db_name" {
  description = "Database name."
  value       = aws_db_instance.this.db_name
}

output "username" {
  description = "Master username."
  value       = aws_db_instance.this.username
}

output "identifier" {
  description = "RDS instance identifier."
  value       = aws_db_instance.this.identifier
}

output "sqlalchemy_url" {
  description = "DATABASE_URL exactly as app.core.config.Settings expects it: SQLAlchemy 2.0 sync DSN, psycopg 3 driver, TLS required. The query string is handed to the driver intact (build-contract section 13.1)."
  value       = "postgresql+psycopg://${aws_db_instance.this.username}:${random_password.master.result}@${aws_db_instance.this.address}:${aws_db_instance.this.port}/${aws_db_instance.this.db_name}?sslmode=require"
  sensitive   = true
}

output "master_password" {
  description = "Generated master password. Exposed so you can run psql or alembic from a bastion; it is already inside the DATABASE_URL secret."
  value       = random_password.master.result
  sensitive   = true
}
