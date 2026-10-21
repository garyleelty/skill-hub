# SkillHub —— 常用开发任务入口
#
# 所有 Python 命令都通过 PYTHONPATH=src 解析 src/skillhub，
# 因此无需先把项目安装进虚拟环境即可运行。
#
# 常用命令：
#   make help      查看所有目标
#   make test      运行单元测试
#   make lint      静态检查
#   make migrate   应用数据库迁移

.DEFAULT_GOAL := help
SHELL := /bin/bash

PYTHON ?= python
IMAGE  ?= skillhub
TAG    ?= latest
BASE_URL ?= http://127.0.0.1:8000

# 让 skillhub 包在未安装的情况下也能被导入
export PYTHONPATH := src

.PHONY: help install install-dev dev run test test-cov lint format typecheck \
        migrate revision seed docker-build docker-up docker-down clean

help: ## 显示所有可用目标
	@echo "SkillHub 可用命令："
	@grep -E '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) \
		| sort \
		| awk 'BEGIN {FS = ":.*?## "}; {printf "  \033[36m%-14s\033[0m %s\n", $$1, $$2}'
	@echo ""

install: ## 安装运行时依赖
	$(PYTHON) -m pip install .

install-dev: ## 以可编辑模式安装项目与开发依赖
	$(PYTHON) -m pip install -e ".[dev]"

dev: ## 启动开发服务器（热重载，监听 0.0.0.0:8000）
	$(PYTHON) -m uvicorn skillhub.main:app --reload --host 0.0.0.0 --port 8000

run: ## 以生产模式启动服务（单 worker）
	$(PYTHON) -m uvicorn skillhub.main:app --host 0.0.0.0 --port 8000 --workers 1

test: ## 运行单元测试
	$(PYTHON) -m pytest -q

test-cov: ## 运行单元测试并生成覆盖率报告（终端 + HTML）
	$(PYTHON) -m pytest -q --cov=src/skillhub --cov-report=term-missing --cov-report=html

lint: ## 静态检查（ruff）
	$(PYTHON) -m ruff check src tests

format: ## 自动格式化并修复可自动修复的问题（会改写文件）
	$(PYTHON) -m ruff format src tests
	$(PYTHON) -m ruff check --fix src tests

typecheck: ## 类型检查（mypy）
	$(PYTHON) -m mypy src

migrate: ## 应用数据库迁移到最新版本
	$(PYTHON) -m alembic upgrade head

revision: ## 创建新的数据库迁移：make revision m="add xxx table"
	$(PYTHON) -m alembic revision -m "$(m)"

seed: ## 向运行中的服务注册演示 Skill：make seed BASE_URL=http://127.0.0.1:8000
	$(PYTHON) scripts/seed_demo_skills.py --base-url $(BASE_URL)

docker-build: ## 构建 Docker 镜像（$(IMAGE):$(TAG)）
	docker build -t $(IMAGE):$(TAG) .

docker-up: ## 启动 docker compose 服务（后台运行）
	docker compose up -d

docker-down: ## 停止并移除 docker compose 服务
	docker compose down

clean: ## 清理构建产物与缓存
	rm -rf build dist ./*.egg-info .pytest_cache .ruff_cache .mypy_cache .coverage htmlcov
	find . -type d -name "__pycache__" -prune -exec rm -rf {} +
