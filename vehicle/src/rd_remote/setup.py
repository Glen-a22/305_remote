from setuptools import setup

package_name = "rd_remote"

setup(
    name=package_name,
    version="1.0.0",
    packages=[package_name],
    data_files=[
        ("share/ament_index/resource_index/packages", ["resource/" + package_name]),
        ("share/" + package_name, ["package.xml"]),
        ("share/" + package_name + "/launch", ["launch/rd.launch.py"]),
        ("share/" + package_name + "/config", ["config/rd_params.yaml"]),
    ],
    install_requires=["setuptools"],
    zip_safe=True,
    maintainer="remote-driving",
    maintainer_email="nvidia@tegra-ubuntu.local",
    description="Remote driving vehicle-side stack (CAN / safety / control / telemetry / video)",
    license="Proprietary",
    tests_require=["pytest"],
    entry_points={
        "console_scripts": [
            "rd_can = rd_remote.can_node:main",
            "rd_safety = rd_remote.safety_node:main",
            "rd_ctrl_gw = rd_remote.ctrl_gw_node:main",
            "rd_telemetry = rd_remote.telemetry_node:main",
            "rd_video = rd_remote.video_node:main",
            "rd_lidar = rd_remote.lidar_node:main",
        ],
    },
)
