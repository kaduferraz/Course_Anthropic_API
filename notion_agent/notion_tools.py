"""
As 4 funções do Notion que o agente vai usar.

Este arquivo NÃO tem nada de IA: são funções Python comuns que conversam
com a API do Notion. Depois, no agente, cada uma vira uma "tool" que o
Claude pode pedir para executar.

Regra de ouro: cada função devolve dados PEQUENOS e LIMPOS (texto simples,
listas curtas). O JSON bruto do Notion é enorme e desperdiça tokens.
"""

import os

from notion_client import Client
from notion_client.helpers import iterate_paginated_api

# O token vem do ambiente (nunca escreva o token no código).
notion = Client(auth=os.environ.get("NOTION_TOKEN"))

MAX_CHARS = 20_000  # limite de texto devolvido por read_page
NOTION_TEXT_LIMIT = 2_000  # o Notion aceita no máximo 2000 caracteres por trecho de texto
NOTION_BLOCKS_PER_REQUEST = 100  # e no máximo 100 blocos por requisição


# ---------------------------------------------------------------------------
# Funções auxiliares (privadas): traduzem entre o formato do Notion e texto
# ---------------------------------------------------------------------------

def _rich_text_to_str(rich_text: list) -> str:
    """O Notion guarda texto como uma lista de pedaços com formatação. Juntamos só o texto."""
    return "".join(part.get("plain_text", "") for part in rich_text)


def _page_title(page: dict) -> str:
    """O título fica numa propriedade do tipo 'title' (o nome dela varia: 'title', 'Name', 'Nome'...)."""
    for prop in page.get("properties", {}).values():
        if prop.get("type") == "title":
            return _rich_text_to_str(prop["title"]) or "(sem título)"
    # Fontes de dados (bancos de dados) guardam o título direto no objeto
    if "title" in page:
        return _rich_text_to_str(page["title"]) or "(sem título)"
    return "(sem título)"


# Prefixos em estilo Markdown para cada tipo de bloco que sabemos ler
_BLOCK_PREFIX = {
    "paragraph": "",
    "heading_1": "# ",
    "heading_2": "## ",
    "heading_3": "### ",
    "bulleted_list_item": "- ",
    "numbered_list_item": "1. ",
    "quote": "> ",
    "callout": "> ",
    "toggle": "▸ ",
}


def _block_to_text(block: dict) -> str:
    """Converte UM bloco do Notion numa linha de texto."""
    btype = block["type"]
    data = block.get(btype, {})

    if btype in _BLOCK_PREFIX:
        return _BLOCK_PREFIX[btype] + _rich_text_to_str(data.get("rich_text", []))
    if btype == "to_do":
        mark = "x" if data.get("checked") else " "
        return f"[{mark}] " + _rich_text_to_str(data.get("rich_text", []))
    if btype == "code":
        return "```\n" + _rich_text_to_str(data.get("rich_text", [])) + "\n```"
    if btype == "child_page":
        return f"[subpágina: {data.get('title', '')} | id: {block['id']}]"
    if btype == "child_database":
        return f"[banco de dados: {data.get('title', '')} | id: {block['id']}]"
    if btype == "divider":
        return "---"
    # Tipos que ainda não tratamos (imagens, tabelas, embeds...): avisamos em vez de esconder
    return f"[bloco não suportado: {btype}]"


def _text_to_blocks(content: str) -> list:
    """Caminho inverso: texto simples (estilo Markdown) -> lista de blocos do Notion."""
    blocks = []
    for line in content.splitlines():
        if not line.strip():
            continue
        if line.startswith("### "):
            btype, text = "heading_3", line[4:]
        elif line.startswith("## "):
            btype, text = "heading_2", line[3:]
        elif line.startswith("# "):
            btype, text = "heading_1", line[2:]
        elif line.startswith(("- ", "* ")):
            btype, text = "bulleted_list_item", line[2:]
        elif line.startswith(("[ ] ", "[x] ")):
            btype, text = "to_do", line[4:]
        else:
            btype, text = "paragraph", line

        # Quebra textos longos em pedaços de até 2000 caracteres
        rich_text = [
            {"type": "text", "text": {"content": text[i:i + NOTION_TEXT_LIMIT]}}
            for i in range(0, len(text), NOTION_TEXT_LIMIT)
        ]
        block = {"object": "block", "type": btype, btype: {"rich_text": rich_text}}
        if btype == "to_do":
            block[btype]["checked"] = line.startswith("[x] ")
        blocks.append(block)
    return blocks


# ---------------------------------------------------------------------------
# As 4 funções que viram tools do agente
# ---------------------------------------------------------------------------

def search_pages(query: str, limit: int = 10) -> list[dict]:
    """
    1) BUSCAR: encontra páginas pelo TÍTULO (a API do Notion não busca dentro do texto).
    Só aparecem páginas compartilhadas com a sua integração.
    """
    response = notion.search(
        query=query,
        filter={"property": "object", "value": "page"},
        sort={"direction": "descending", "timestamp": "last_edited_time"},
        page_size=min(limit, 100),
    )
    return [
        {
            "id": page["id"],
            "title": _page_title(page),
            "url": page.get("url"),
            "last_edited": page.get("last_edited_time"),
        }
        for page in response["results"]
    ]


def read_page(page_id: str, max_depth: int = 2) -> str:
    """
    2) LER: devolve o conteúdo de uma página como texto simples.
    Lê blocos filhos (toggles, listas aninhadas) até `max_depth` níveis.
    """
    page = notion.pages.retrieve(page_id=page_id)
    lines = [f"# {_page_title(page)}", ""]

    def walk(block_id: str, depth: int) -> None:
        # iterate_paginated_api busca todas as "páginas" de resultados (100 blocos por vez)
        for block in iterate_paginated_api(notion.blocks.children.list, block_id=block_id):
            lines.append("  " * depth + _block_to_text(block))
            # Subpáginas não são abertas aqui: o agente pode chamar read_page nelas se quiser
            if block.get("has_children") and depth < max_depth and block["type"] != "child_page":
                walk(block["id"], depth + 1)

    walk(page_id, 0)
    text = "\n".join(lines)

    if len(text) > MAX_CHARS:
        text = text[:MAX_CHARS] + f"\n\n[... página cortada em {MAX_CHARS} caracteres]"
    return text


def create_page(parent_page_id: str, title: str, content: str = "") -> dict:
    """
    3) CRIAR: cria uma página nova dentro de outra página.
    `content` é texto simples (aceita '# título', '- item', '[ ] tarefa').
    """
    blocks = _text_to_blocks(content)
    page = notion.pages.create(
        parent={"page_id": parent_page_id},
        properties={"title": {"title": [{"type": "text", "text": {"content": title}}]}},
        children=blocks[:NOTION_BLOCKS_PER_REQUEST],
    )
    # Se tiver mais de 100 blocos, o resto vai em requisições extras
    if len(blocks) > NOTION_BLOCKS_PER_REQUEST:
        _append_blocks(page["id"], blocks[NOTION_BLOCKS_PER_REQUEST:])
    return {"id": page["id"], "title": title, "url": page.get("url")}


def append_to_page(page_id: str, content: str) -> dict:
    """4) ACRESCENTAR: adiciona texto no FINAL de uma página existente (nunca apaga nada)."""
    blocks = _text_to_blocks(content)
    if not blocks:
        return {"page_id": page_id, "blocks_added": 0}
    _append_blocks(page_id, blocks)
    return {"page_id": page_id, "blocks_added": len(blocks)}


def _append_blocks(block_id: str, blocks: list) -> None:
    for i in range(0, len(blocks), NOTION_BLOCKS_PER_REQUEST):
        notion.blocks.children.append(
            block_id=block_id, children=blocks[i:i + NOTION_BLOCKS_PER_REQUEST]
        )
