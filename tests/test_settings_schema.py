# -*- coding: utf-8 -*-
import os
import re
import unittest
from xml.etree import ElementTree


ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))


class SettingsAndAddonSchemaTest(unittest.TestCase):
    def test_addon_xml_valid(self):
        tree = ElementTree.parse(os.path.join(ROOT, 'addon.xml'))
        addon = tree.getroot()
        self.assertEqual(addon.attrib['id'], 'plugin.audio.ytm4k')
        self.assertTrue(addon.attrib['version'])
        self.assertTrue(os.path.isfile(os.path.join(ROOT, 'resources', 'media', 'icon.png')))

    def test_every_settings_label_exists_in_strings_po(self):
        with open(
            os.path.join(ROOT, 'resources', 'language', 'resource.language.en_gb', 'strings.po'),
            'r',
            encoding='utf-8',
        ) as fh:
            po_text = fh.read()
        defined_ids = set(re.findall(r'msgctxt\s+"#(\d+)"', po_text))

        tree = ElementTree.parse(os.path.join(ROOT, 'resources', 'settings.xml'))
        root = tree.getroot()
        referenced = set()
        for elem in root.iter():
            for attr in ('label', 'help'):
                val = elem.attrib.get(attr, '')
                if val.isdigit():
                    referenced.add(val)
            if elem.tag == 'heading' and (elem.text or '').strip().isdigit():
                referenced.add(elem.text.strip())

        missing = sorted(referenced - defined_ids)
        self.assertEqual(missing, [], 'Missing strings.po IDs: %s' % missing)


if __name__ == '__main__':
    unittest.main()
