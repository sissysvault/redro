"""Extend Redroid's primary audio policy with phone output ports."""

from copy import deepcopy
import xml.etree.ElementTree as ET


PRIMARY_POLICY = "vendor/etc/primary_audio_policy_configuration.xml"
EARPIECE = "AUDIO_DEVICE_OUT_EARPIECE"
SPEAKER = "AUDIO_DEVICE_OUT_SPEAKER"


def patch_primary_policy(data):
    parser = ET.XMLParser(target=ET.TreeBuilder(insert_comments=True))
    try:
        module = ET.fromstring(data, parser=parser)
    except ET.ParseError as error:
        raise ValueError(f"Invalid primary audio policy XML: {error}") from error
    if module.tag != "module" or module.get("name") != "primary":
        raise ValueError("Expected a standalone primary audio policy module")
    devices = module.find("devicePorts")
    attached = module.find("attachedDevices")
    routes = module.find("routes")
    if devices is None or attached is None or routes is None:
        raise ValueError("Primary audio policy is missing device ports, attachments, or routes")
    if devices.find(f"devicePort[@type='{EARPIECE}']") is not None:
        return data

    speaker = devices.find(f"devicePort[@type='{SPEAKER}'][@role='sink']")
    if speaker is None or not speaker.get("tagName"):
        raise ValueError("Primary audio policy does not declare a speaker output")
    speaker_name = speaker.attrib["tagName"]
    speaker_route = next((route for route in routes.findall("route[@type='mix']")
                          if route.get("sink") == speaker_name), None)
    output = module.find("mixPorts/mixPort[@flags='AUDIO_OUTPUT_FLAG_PRIMARY'][@role='source']")
    if (speaker_route is None or output is None or not output.get("name")
            or not speaker_route.get("sources")):
        raise ValueError("Primary audio policy does not route a primary mix to the speaker")
    if output.attrib["name"] not in {source.strip() for source in speaker_route.attrib["sources"].split(",")}:
        raise ValueError("Speaker route does not use the primary audio mix")
    primary_profiles = output.findall("profile[@samplingRates]")
    if not primary_profiles:
        raise ValueError("Primary audio policy does not declare sampling rates")
    if devices.find("devicePort[@tagName='Earpiece']") is not None:
        raise ValueError("The Earpiece port name is already in use")

    earpiece = ET.SubElement(devices, "devicePort", tagName="Earpiece", type=EARPIECE, role="sink")
    earpiece.extend(deepcopy(primary_profiles))
    if speaker.find("profile") is None:
        speaker.extend(deepcopy(primary_profiles))
    ET.SubElement(attached, "item").text = "Earpiece"
    ET.SubElement(routes, "route", type="mix", sink="Earpiece", sources=output.attrib["name"])
    ET.indent(module)
    return ET.tostring(module, encoding="utf-8", xml_declaration=True) + b"\n"
