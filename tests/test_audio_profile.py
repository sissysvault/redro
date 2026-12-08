import unittest
import xml.etree.ElementTree as ET

from audio_profile import patch_primary_policy


class AudioProfileTest(unittest.TestCase):
    def test_adds_earpiece_using_primary_mix_rates_and_keeps_default_output(self):
        original = b"""<module name="primary" halVersion="2.0">
          <attachedDevices><item>Speaker</item><item>Mic</item></attachedDevices>
          <defaultOutputDevice>Speaker</defaultOutputDevice>
          <mixPorts><mixPort name="primary output" flags="AUDIO_OUTPUT_FLAG_PRIMARY" role="source">
            <profile name="" format="AUDIO_FORMAT_PCM_16_BIT" samplingRates="44100"
                     channelMasks="AUDIO_CHANNEL_OUT_STEREO"/>
          </mixPort></mixPorts>
          <devicePorts>
            <devicePort tagName="Speaker" type="AUDIO_DEVICE_OUT_SPEAKER" role="sink"/>
            <devicePort tagName="Mic" type="AUDIO_DEVICE_IN_BUILTIN_MIC" role="source"/>
          </devicePorts>
          <routes><route type="mix" sink="Speaker" sources="primary output"/></routes>
        </module>"""
        patched = patch_primary_policy(original)
        module = ET.fromstring(patched)
        self.assertEqual(module.findtext("defaultOutputDevice"), "Speaker")
        self.assertEqual([port.text for port in module.findall("attachedDevices/item")],
                         ["Speaker", "Mic", "Earpiece"])
        for name in ("Speaker", "Earpiece"):
            port = module.find(f"devicePorts/devicePort[@tagName='{name}']/profile")
            self.assertEqual(port.attrib["samplingRates"], "44100")
        self.assertEqual(module.find("routes/route[@sink='Earpiece']").attrib["sources"],
                         "primary output")
        self.assertEqual(patch_primary_policy(patched), patched)
