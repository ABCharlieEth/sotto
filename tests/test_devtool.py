"""Checks a real build of zcash-devtool, so that moving to another commit cannot change unseen which keys are read and what
an invoice address carries. Skipped unless ZC_DEVTOOL is set. Needs a network connection."""
import os, re, subprocess, sys, tempfile, unittest
from unittest import mock

os.environ["ZC_DATA"] = "/nonexistent"   # each test below has a folder of its own
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from zcheckout import config, devtool

# testnet keys of a throwaway wallet, as ZIP 316 Revision 2: one with a post-quantum, an Orchard and a Sapling part, and one
# with the Sapling part alone
ALL = ("uvftest1t06qf4wee6su6ge67w428z0m979vx2mta5fca36cjjt0nnmmkzn3t0hnr9p0vz9ez4gg2tll8ml9r3c43lk0fgs33ywqtwz0a8na45"
       "lm0elplg75tw8w8ptq62arye6tedyfkl0ps48grfy6sgzll9yfh0jcw8utnl09sk78qljadve97mex9dmz88vt8uy03j2wenh93h9w696z9yg8"
       "004aa78nljhv52w26xgfeawh36qxh4j8tchgs27gvmrnymty50rqln22gv8yk74g25ngu4vh9dcrvqcqyqt70vdkye3cmwj25f4c3879kd6734"
       "zqgamjvqezgl92aedv7wy8ns2ymhz79ephp7mg04zrvus50h3x5kxxzn0p8mytj3g2syvhuwuryplw4te80uwcgfa3lu85f8eu8nvqa8mky8cl"
       "r730vnncjdag8h87nxapj8vc3r2l0xquqtfjpcrhree8mdw4sdlt0ch8kp6mzne9wvwq9uy8rm")
SAPLING = ("uvftest1cvt4p7s3hlds4szv3n3u7stjae95na0p0nqatdzvspw3uz2k49hf9a42wgf2y9etdakd2aqn3g6fj5svh773092s7z7hyu5h4x4vv2"
       "0kqx2d8stklm0h867c8yujv6246phyw6dkpcsys6vq4vj90act2t9g7skyjnhnn0jw2yt4zse4phfarm3jdssyngdvgkzh6ynxpwwdrmfl584y"
       "n0c6vzmvfm5y0e0lpm2zjvzg294a")

@unittest.skipUnless(os.environ.get("ZC_DEVTOOL"), "ZC_DEVTOOL is not set")
class RealTool(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory(); self.addCleanup(d.cleanup)
        p = mock.patch.object(config, "DATA", d.name); p.start(); self.addCleanup(p.stop)

    def receivers(self, address):
        p = subprocess.run([config.DEVTOOL, "inspect", address], stdin=subprocess.DEVNULL, capture_output=True, text=True, timeout=10); out = p.stdout + p.stderr
        return set(re.findall(r"^ +- (Orchard|Sapling|Transparent)", out, re.M))

    def test_a_key_with_a_post_quantum_part(self):
        self.assertLessEqual({"Orchard", "Sapling"}, devtool.key_parts(ALL))
        devtool.init_view_only("W", "Shop", ALL); made = [devtool.new_address("W") for _ in range(20)]
        self.assertEqual(len(set(made)), 20)
        for address in made: self.assertEqual(self.receivers(address), {"Orchard"})

    def test_a_key_with_only_a_sapling_part(self):
        self.assertEqual(devtool.key_parts(SAPLING), {"Sapling"})
        devtool.init_view_only("W", "Shop", SAPLING); self.assertRaises(RuntimeError, devtool.new_address, "W")

if __name__ == "__main__":
    unittest.main()
