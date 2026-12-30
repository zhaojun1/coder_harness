def sum_from_one(nums):
    total = 0
    for i in range(1, len(nums) + 1):
        total += nums[i]
    return total
