"""Exercise the published tools through a real MCP stdio session."""

import asyncio
import os
import sys

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client


async def main():
    process = StdioServerParameters(
        command=sys.executable, args=["-m", "equipment_catalog_mcp.server"],
        env={"EKF_ETIM_XML": path} if (path := os.environ.get("EKF_ETIM_XML")) else None,
    )
    async with stdio_client(process) as (reader, writer):
        async with ClientSession(reader, writer) as client:
            await client.initialize()
            assert {tool.name for tool in (await client.list_tools()).tools} == {
                "list_vendors", "get_product", "search_products", "list_vendor_documents", "search_vendor_pdf",
                "watch_catalog", "list_catalog_watches", "check_catalog_updates", "list_catalog_changes",
                "stop_catalog_watch",
            }

            async def call(name, args):
                result = await client.call_tool(name, args)
                assert not result.isError and result.structuredContent, result
                return result.structuredContent

            examples = {
                "dkc": ("35026", "useful_section_mm2", 19600),
                "iek": ("KA-VD14-1-016-C-030-A", "residual_current_ma", 30),
                "ekf": ("rcbo6-1pn-6D-30-ac-av", "current_a", 6),
                "eurolan": ("19C-U6-12WT-B305", "cable_diameter_mm", 6.3),
                "systeme-electric": ("BA10-007B", "pole_configuration", "1P"),
                "hyperline": ("UUTP4-C6-S23-IN-LSZH-WH-305", "cable_diameter_mm", 6.2),
            }
            outputs = await asyncio.gather(*[
                call("get_product", {"vendor": vendor, "sku": data[0]})
                for vendor, data in examples.items()
            ])
            for (vendor, (sku, field, value)), result in zip(examples.items(), outputs):
                assert result["products"], result
                card = result["products"][0]
                assert card["sku"] == sku and card["attributes"][field] == value, card
                assert card["source_url"].startswith("https://"), card
                print(vendor, sku, card["attributes"][field], card["source_url"], "docs", len(card["documents"]))
            eurolan_card = outputs[list(examples).index("eurolan")]["products"][0]
            assert any(d["kind"] == "datasheet" for d in eurolan_card["documents"])

            async_results = await asyncio.gather(
                call("search_products", {
                    "query": "лоток 400х50",
                    "vendor": "dkc",
                    "limit": 3,
                    "requirements": [{"field": "width_mm", "value": 400},
                                     {"field": "height_mm", "value": 50}],
                }),
                call("search_products", {"query": "Этюд переключатель", "vendor": "systeme-electric", "limit": 2}),
                call("search_products", {
                    "query": "19C-U6-12WT",
                    "vendor": "eurolan",
                    "limit": 2,
                    "requirements": [{"field": "category", "value": "6"},
                                     {"field": "screen", "value": "U/UTP"},
                                     {"field": "cable_diameter_mm", "op": "lte", "value": 6.5}],
                }),
                call("list_vendor_documents", {"vendor": "dkc", "query": "Vulcan"}),
            )
            for group in async_results[:-1]:
                assert group["products"], group
                print(group["query"], [p["sku"] for p in group["products"]])
            assert len(async_results[-1]["result"][0]["documents"]) == 3, async_results[-1]
            evidence = await call("search_vendor_pdf", {
                "vendor": "ДКС",
                "url": "https://firelines.dkc.ru/files/instructions/okp/DKC-2019_FCP.pdf",
                "query": "DKC-2019.FCP.04",
            })
            assert evidence["page_count"] == 28 and any(h["page"] == 15 for h in evidence["hits"]), evidence
            print(evidence["query"], [h["page"] for h in evidence["hits"]])


if __name__ == "__main__":
    asyncio.run(main())
