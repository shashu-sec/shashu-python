"""Shashu framework integrations (LangChain, LangGraph, LlamaIndex, CrewAI).

Each module imports its target framework lazily so installing trustgate alone
does not pull in heavyweight optional dependencies. Import directly from
`shashu.middleware.<framework>` for the full API.
"""
