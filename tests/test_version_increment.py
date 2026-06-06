from __future__ import annotations


class TestSemanticVersionIncrement:
    """测试语义化版本号递增"""

    def test_increment_patch_version(self):
        """递增 patch 版本号"""
        from skillhub.service import increment_version

        assert increment_version("1.0.0", "patch") == "1.0.1"
        assert increment_version("2.3.9", "patch") == "2.3.10"

    def test_increment_minor_version(self):
        """递增 minor 版本号"""
        from skillhub.service import increment_version

        assert increment_version("1.0.0", "minor") == "1.1.0"
        assert increment_version("2.3.9", "minor") == "2.4.0"

    def test_increment_major_version(self):
        """递增 major 版本号"""
        from skillhub.service import increment_version

        assert increment_version("1.0.0", "major") == "2.0.0"
        assert increment_version("2.3.9", "major") == "3.0.0"

    def test_increment_defaults_to_patch(self):
        """默认递增 patch 版本号"""
        from skillhub.service import increment_version

        assert increment_version("1.0.0") == "1.0.1"

    def test_increment_handles_invalid_version(self):
        """处理无效版本号"""
        from skillhub.service import increment_version

        # 无效版本号应该默认递增 patch
        assert increment_version("invalid") == "1.0.1"
        assert increment_version("") == "1.0.1"
