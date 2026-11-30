import gatt_link_ble


def test_package_is_importable() -> None:
    assert gatt_link_ble.__name__ == "gatt_link_ble"


def test_custom_parser_protocol_is_exported() -> None:
    assert gatt_link_ble.BaseGattParser.__name__ == "BaseGattParser"
    assert "BaseGattParser" in gatt_link_ble.__all__
