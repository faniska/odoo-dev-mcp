# Odoo MCP Server for LM Studio

This MCP (Model Context Protocol) server provides tools for analyzing Odoo codebase structure and can be integrated with LM Studio for local LLM development.

## Features

- Configure Odoo installation path
- Browse files in Odoo folder
- Find modules by name
- Read module structure (models)
- Read module views structure
- Get model fields
- Get model views
- Get Odoo installation information

## Installation

1. Install Python 3.8+ if not already installed

2. Install the MCP server:
```bash
pip install -e .