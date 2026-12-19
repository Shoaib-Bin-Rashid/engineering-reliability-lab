output "vpc_id" {
  description = "VPC ID hosting the reliability lab stack"
  value       = aws_vpc.rellab.id
}

output "postgres_endpoint" {
  description = "RDS PostgreSQL endpoint"
  value       = aws_db_instance.ledger_pg.endpoint
}

output "redis_endpoint" {
  description = "ElastiCache Redis primary node endpoint"
  value       = aws_elasticache_cluster.ledger_redis.cache_nodes[0].address
}

output "ecs_cluster_arn" {
  description = "ECS cluster ARN for FastAPI tasks"
  value       = aws_ecs_cluster.api.arn
}
