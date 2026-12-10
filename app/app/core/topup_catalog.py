# Keep historical product keys for completing purchases opened before the catalog change.
# Each new product keeps its existing dollar price while using its own Paddle price ID.
CURRENT_TOPUPS = {
    "topup_v2_500": (500, "topup_250"),
    "topup_v2_1000": (1000, "topup_500"),
    "topup_v2_1500": (1500, "topup_750"),
}
