"""Load stable rig sheets without replacing measurements entered by operators."""
from domain.arcade_book import add_span
from domain.rig_book import add_tile, add_trial
from domain.rig_fixtures import SPANS, STREETS, TILE_STOCK, TILES, rain_sheets
from domain import street_book


def seed(conn):
    for index, profile in enumerate(TILES):
        tile = add_tile(conn, profile, on_conflict=True)
        for sample in rain_sheets(index):
            add_trial(conn, tile["id"], sample, on_conflict=True)
    for span in SPANS:
        add_span(conn, span, on_conflict=True)
    for code, revision, quantity in TILE_STOCK:
        street_book.seed_stock(conn, code, revision, quantity)
    for code, name, span_codes in STREETS:
        street_book.seed_street(conn, code, name, span_codes)
